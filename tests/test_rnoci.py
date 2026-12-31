"""Fast tests. They need the rns package, but no network, no Docker and no radio.

Run with:  python -m pytest
"""

import http.client
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from rnoci import proxy as proxy_module
from rnoci.common import digest_of, error_text
from rnoci.gateway import Gateway
from rnoci.link import Unreachable
from rnoci.outbox import Outbox
from rnoci.registry import Registry
from rnoci.store import Store
from rnoci.updates import MAX_SIZE, UpdateListener, pack_updates, unpack_updates

LAYER = bytes(range(256)) * 1000                       # 256 kB
CONFIG = b'{"architecture":"amd64","os":"linux"}'


def manifest_for(*blobs):
    config, *layers = blobs
    return json.dumps({
        "schemaVersion": 2,
        "config": {"digest": digest_of(config), "size": len(config)},
        "layers": [{"digest": digest_of(b), "size": len(b)} for b in layers]}).encode()


class FakeRegistry:
    """The few registry answers that the gateway relies on, kept in memory."""

    url = "http://fake"

    def __init__(self):
        self.blobs, self.manifests = {}, {}

    def request(self, method, path, headers=None, body=None, length=None, limit=None):
        repo, _, name = path[4:].rpartition("/")
        repo, _, kind = repo.rpartition("/")
        if kind == "blobs":
            data = self.blobs.get(name)
            if data is None:
                return 404, {}, b""
            if method == "HEAD":
                return 200, {"content-length": str(len(data))}, b""
            first, last = headers["Range"][6:].split("-")
            return 206, {}, data[int(first):int(last) + 1]
        if method == "PUT":
            self.manifests[f"{repo}:{name}"] = body
            return 201, {}, b""
        data = self.manifests.get(f"{repo}:{name}")
        return (200, {"content-type": "application/json"}, data) if data else (404, {}, b"")

    def upload_blob(self, repo, digest, path):
        with open(path, "rb") as handle:
            self.blobs[digest] = handle.read()
        return 201, {}, b""


class FakeLink:
    """Calls the gateway directly. `up` is the state of the link, `cut_after` drops it later."""

    def __init__(self, gateway):
        self.handlers = {"req": gateway.on_request, "stat": gateway.on_stat,
                         "put": gateway.on_put, "commit": gateway.on_commit}
        self.up = True
        self.cut_after = None
        self.failures = 0
        self.part_size = 50_000
        self.calls = []

    def call(self, name, *data, timeout=30):
        if self.cut_after == 0:
            self.up, self.cut_after = False, None
        elif self.cut_after:
            self.cut_after -= 1
        if not self.up:
            self.failures += 1
            raise Unreachable("the link is down")
        self.failures = 0
        self.calls.append((name, data))
        return self.handlers[name](*data)

    call_now = call

    def adapt_part_size(self, size, seconds):
        pass


@pytest.fixture
def gateway(tmp_path):
    return Gateway(FakeRegistry(), str(tmp_path / "gateway"))


@pytest.fixture
def link(gateway):
    return FakeLink(gateway)


@pytest.fixture
def store(tmp_path, link):
    return Store(str(tmp_path / "cache"), link)


@pytest.fixture
def proxy(store, link, monkeypatch):
    """The real HTTP proxy on a free port. Returns a function that sends one request."""
    monkeypatch.setattr(proxy_module, "ANSWER_WITHIN", 2)
    handler = type("Handler", (proxy_module.ProxyHandler,), {
        "store": store, "link": link, "outbox": Outbox(store, link)})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def send(method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
        connection.request(method, path, body, headers or {})
        answer = connection.getresponse()
        return answer.status, dict(answer.getheaders()), answer.read()

    yield send
    server.shutdown()


def push(send, tag="v1", layer=LAYER):
    for blob in (CONFIG, layer):
        _, headers, _ = send("POST", "/v2/lab/app/blobs/uploads/")
        status, *_ = send("PUT", f"{headers['Location']}?digest={digest_of(blob)}", blob)
        assert status == 201
    return send("PUT", f"/v2/lab/app/manifests/{tag}", manifest_for(CONFIG, layer))[0]


def wait_until(check, seconds=20):
    end = time.time() + seconds
    while not check():
        assert time.time() < end, "timed out"
        time.sleep(0.05)


# names ------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/v2/a/../b/manifests/v1", "/v2/A/manifests/v1", "/v2//manifests/v1",
                                  "/v2/a/manifests/../../x", "/v2/a/blobs/sha256:123"])
def test_unsafe_paths_are_refused(gateway, path):
    assert gateway.on_request("GET", path, {"Range": "bytes=0-1"}, b"")[0] == 405


def test_the_gateway_forwards_only_what_a_client_needs(gateway):
    blob = f"/v2/lab/app/blobs/{digest_of(LAYER)}"
    assert gateway.on_request("DELETE", blob, {}, b"")[0] == 405
    assert gateway.on_request("GET", blob, {}, b"")[0] == 405            # a whole blob, no range
    assert gateway.on_request("DELETE", "/v2/lab/app/manifests/v1", {}, b"")[0] == 405


# access list ------------------------------------------------------------------------------

@pytest.mark.parametrize("known, public_read, method, allowed", [
    (True, False, "GET", True), (True, False, "PUT", True), (False, False, "GET", False),
    (False, True, "GET", True), (False, True, "PUT", False)])
def test_access_list(gateway, known, public_read, method, allowed):
    class Identity:
        hash = b"client"
    gateway.allowed = {b"client"} if known else set()
    gateway.public_read = public_read
    answer = gateway.answer("req", lambda method: "done", [method], Identity)
    assert answer == ({"ok": "done"} if allowed else {"denied": True, "identified": True})


# uploads ----------------------------------------------------------------------------------

def test_a_repeated_part_is_not_stored_twice(gateway):
    digest = digest_of(b"abcdef")
    assert gateway.on_put(digest, 0, b"abc") == 3
    assert gateway.on_put(digest, 0, b"abc") == 3        # the answer got lost, so it is sent again
    assert gateway.on_put(digest, 3, b"def") == 6
    assert gateway.on_commit("lab/app", digest)[0] == 201
    assert gateway.registry.blobs[digest] == b"abcdef"


def test_a_damaged_upload_never_reaches_the_registry(gateway):
    digest = digest_of(b"good")
    gateway.on_put(digest, 0, b"evil")
    assert gateway.on_commit("lab/app", digest)[0] == 400
    assert gateway.registry.blobs == {} and gateway.on_stat(digest) == 0


# downloads --------------------------------------------------------------------------------

def test_a_download_resumes_after_a_cut(gateway, link, store):
    digest = digest_of(LAYER)
    gateway.registry.blobs[digest] = LAYER
    link.cut_after = 3
    with pytest.raises(Unreachable):
        list(store.read_blob("lab/app", digest, len(LAYER), 0))
    received = os.path.getsize(store.path("partial", digest[7:]))
    assert received == 3 * link.part_size

    link.up, link.calls = True, []
    assert b"".join(store.read_blob("lab/app", digest, len(LAYER), 0)) == LAYER
    assert link.calls[0][1][2]["Range"].startswith(f"bytes={received}-")


def test_a_damaged_download_is_thrown_away(gateway, store):
    digest = digest_of(LAYER)
    gateway.registry.blobs[digest] = LAYER[:-1] + b"!"
    with pytest.raises(RuntimeError, match="damaged"):
        list(store.read_blob("lab/app", digest, len(LAYER), 0))
    assert os.listdir(store.path("blobs")) == os.listdir(store.path("partial")) == []


# the proxy, as docker sees it -------------------------------------------------------------

def test_push_then_pull(gateway, proxy):
    assert push(proxy) == 201
    assert gateway.registry.blobs[digest_of(LAYER)] == LAYER
    status, headers, body = proxy("GET", "/v2/lab/app/manifests/v1")
    assert status == 200 and headers["Docker-Content-Digest"] == digest_of(body)
    assert proxy("GET", f"/v2/lab/app/blobs/{digest_of(LAYER)}")[2] == LAYER
    assert ("lab/app", "v1") in gateway.updates          # the change will be announced


def test_a_push_waits_for_the_link(gateway, link, proxy):
    link.up = False
    assert push(proxy) == 201
    assert gateway.registry.manifests == {}
    link.up = True
    wait_until(lambda: "lab/app:v1" in gateway.registry.manifests)


def test_a_known_image_can_be_pulled_without_the_link(link, proxy):
    push(proxy)
    link.up = False
    assert proxy("GET", "/v2/lab/app/manifests/v1")[0] == 200
    assert proxy("GET", f"/v2/lab/app/blobs/{digest_of(LAYER)}")[2] == LAYER
    assert proxy("GET", "/v2/lab/app/manifests/unknown")[0] == 503


def test_part_of_a_layer(proxy):
    push(proxy)
    status, headers, body = proxy("GET", f"/v2/lab/app/blobs/{digest_of(LAYER)}",
                                  headers={"Range": "bytes=10-19"})
    assert (status, body) == (206, LAYER[10:20])
    assert headers["Content-Range"] == f"bytes 10-19/{len(LAYER)}"


def test_an_upload_with_the_wrong_digest_is_refused(proxy):
    _, headers, _ = proxy("POST", "/v2/lab/app/blobs/uploads/")
    assert proxy("PUT", f"{headers['Location']}?digest={digest_of(b'other')}", b"data")[0] == 400


def test_a_broken_outbox_entry_does_not_block_the_next_push(gateway, store, link):
    with open(store.path("outbox", "1.json"), "w") as handle:
        handle.write("")                                 # what a power cut can leave behind
    body = manifest_for(CONFIG)
    gateway.registry.blobs[digest_of(CONFIG)] = CONFIG
    outbox = Outbox(store, link)
    outbox.add("lab/app", "v2", store.save_manifest(body, "application/json"), "application/json")
    wait_until(lambda: "lab/app:v2" in gateway.registry.manifests)
    assert os.listdir(store.path("failed")) == ["1.json"]


# registry login ---------------------------------------------------------------------------

class TokenRegistry(BaseHTTPRequestHandler):
    """Asks for a token before it answers, the way Harbor does."""

    def do_GET(self):
        login = self.headers.get("Authorization", "")
        if self.path.startswith("/token?"):
            if login == "Basic cm9ib3Q6c2VjcmV0":                    # robot:secret
                return self.answer(200, b'{"token": "good"}')
            return self.answer(401)
        if login == "Bearer good":
            return self.answer(200, b"manifest")
        realm = f"http://127.0.0.1:{self.server.server_port}/token"
        self.answer(401, challenge=f'Bearer realm="{realm}",service="harbor",scope="repository:lab/app:pull"')

    def answer(self, status, body=b"", challenge=None):
        self.send_response(status)
        if challenge:
            self.send_header("WWW-Authenticate", challenge)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


@pytest.fixture
def token_registry():
    server = ThreadingHTTPServer(("127.0.0.1", 0), TokenRegistry)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_login_with_a_token(token_registry):
    registry = Registry(token_registry, "robot", "secret")
    status, _, body = registry.request("GET", "/v2/lab/app/manifests/v1")
    assert (status, body) == (200, b"manifest")


def test_a_wrong_password_is_explained(token_registry):
    registry = Registry(token_registry, "robot", "wrong")
    status, headers, body = registry.request("GET", "/v2/lab/app/manifests/v1")
    assert status == 403 and "www-authenticate" not in headers
    assert "check its login" in error_text(body)


def test_docker_hears_why_the_registry_refused(gateway, proxy):
    refusal = json.dumps({"errors": [{"code": "DENIED", "message": "quota exceeded"}]}).encode()
    gateway.registry.upload_blob = lambda *_: (403, {}, refusal)
    push(proxy)
    status, _, body = proxy("PUT", "/v2/lab/app/manifests/v1", manifest_for(CONFIG, LAYER))
    assert (status, error_text(body)) == (403, "quota exceeded")


# signed updates ---------------------------------------------------------------------------

OLD, NEW = digest_of(b"old"), digest_of(b"new")


def test_updates_survive_packing_and_fit_in_one_packet():
    updates = {("lab/app", f"v{number}"): (NEW, number) for number in range(1, 20)}
    packed = pack_updates(updates)
    assert len(packed) <= MAX_SIZE
    assert unpack_updates(packed)[0] == ("lab/app", "v19", NEW, 19)          # the newest comes first


def test_updates_are_filtered_and_never_go_back():
    listener = UpdateListener("ab" * 16)
    handled = []

    def announce(sender, digest, when, repo="lab/app"):
        before = dict(listener.latest)
        listener.received_announce(sender, None, pack_updates({(repo, "live"): (digest, when)}))
        if listener.latest != before:
            handled.append((repo, digest))

    ours, stranger = bytes.fromhex("ab" * 16), b"x" * 16
    announce(stranger, NEW, 5)
    announce(ours, NEW, 5, repo="../../etc")
    assert handled == []
    announce(ours, NEW, 5)
    announce(ours, OLD, 4)
    announce(ours, NEW, 5)
    assert handled == [("lab/app", NEW)]
