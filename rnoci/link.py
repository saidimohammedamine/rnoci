"""The proxy's connection to the gateway. It is expected to break, and repairs itself."""

import threading
import time

import RNS

from rnoci.common import ANSWER_WITHIN, APP_NAME, MAX_PART, MIN_PART, log

SECONDS_PER_PART = 8                         # what one part of a layer should take
LONGEST_PAUSE = 30                           # between two attempts to reconnect


class Unreachable(Exception):
    """The gateway did not answer."""


class Denied(Exception):
    """The gateway answered that this machine is not on its access list."""


class GatewayLink:
    """Sends one request at a time.

    Use call() for background work, which may wait for hours.
    Use call_now() when docker is waiting: it gives up in time to still answer docker.
    """

    def __init__(self, gateway_address, identity, patience):
        self.address = bytes.fromhex(gateway_address)
        self.identity = identity
        self.patience = patience             # how long call() keeps trying, in seconds
        self.part_size = 32_768              # adapts to the speed of the link

        self.link = None
        self.in_use = threading.Lock()
        self.failures = 0                    # failed attempts in a row
        self.offline_until = 0               # until then, call_now() fails at once

        self.docker_waiting = 0              # number of call_now() in progress
        self.docker_waiting_guard = threading.Lock()

    # ------------------------------------------------------------------ sending requests

    def call(self, name, *data, timeout=30):
        return self._call(name, data, timeout, self.patience, docker_waits=False)

    def call_now(self, name, *data):
        if time.time() < self.offline_until:
            raise Unreachable("the gateway could not be reached a moment ago")
        with self.docker_waiting_guard:
            self.docker_waiting += 1
        try:
            return self._call(name, data, ANSWER_WITHIN, ANSWER_WITHIN, docker_waits=True)
        finally:
            with self.docker_waiting_guard:
                self.docker_waiting -= 1

    def _call(self, name, data, timeout, patience, docker_waits):
        """Repeat the request until it is answered. Every request is safe to repeat."""
        deadline = time.time() + patience
        pause = 1
        times_identified = 0
        while True:
            while self.docker_waiting and not docker_waits:
                time.sleep(0.05)             # background work lets docker go first

            time_left = max(1, min(20, deadline - time.time()))
            try:
                answer = self._send(name, data, timeout, time_left, docker_waits)
            except Unreachable as error:
                self.failures += 1
                if time.time() + pause > deadline:
                    self.offline_until = time.time() + 10
                    raise
                log(f"{error}, trying again in {pause} s")
                time.sleep(pause)
                pause = min(pause * 2, LONGEST_PAUSE)
                continue

            self.failures = 0
            self.offline_until = 0
            if "ok" in answer:
                return answer["ok"]
            if "error" in answer:
                raise RuntimeError(answer["error"])
            if answer["identified"] or times_identified == 2:
                raise Denied(f"the gateway does not allow {self.identity.hash.hex()}")
            times_identified += 1            # our introduction got lost, so repeat it
            self._identify_again()

    def _send(self, name, data, timeout, time_left, docker_waits):
        if not self.in_use.acquire(timeout=time_left):
            raise Unreachable("the link is busy")
        try:
            if docker_waits:
                timeout = min(timeout, time_left)
            link = self._connect(time_left, docker_waits)
            finished = threading.Event()
            receipt = link.request(name, list(data), timeout=timeout,
                                   response_callback=lambda _: finished.set(),
                                   failed_callback=lambda _: finished.set())
            if receipt is False:
                raise Unreachable("the request could not be sent")

            self._wait_for_answer(link, receipt, finished, timeout)
            if receipt.response is None:
                link.teardown()
                self.link = None
                raise Unreachable("no answer from the gateway")
            return receipt.response
        finally:
            self.in_use.release()

    @staticmethod
    def _wait_for_answer(link, receipt, finished, timeout):
        """Wait as long as something moves.

        Reticulum 1.6.2 does not tell us when an answer fails halfway, so we watch the progress.
        """
        last_progress = None
        last_change = time.time()
        while not finished.wait(0.25):
            sent = receipt.resource.get_progress() if receipt.resource else None
            progress = (receipt.status, receipt.progress, sent)
            if progress != last_progress:
                last_progress = progress
                last_change = time.time()
            stalled = time.time() - last_change > timeout
            if stalled or link.status != RNS.Link.ACTIVE:
                return

    # ------------------------------------------------------------------ connecting

    def _connect(self, time_left, docker_waits):
        if self.link and self.link.status == RNS.Link.ACTIVE:
            return self.link

        deadline = time.time() + time_left
        self._find_path(deadline)
        gateway = RNS.Destination(RNS.Identity.recall(self.address), RNS.Destination.OUT,
                                  RNS.Destination.SINGLE, APP_NAME, "gateway")
        opened, closed = threading.Event(), threading.Event()
        link = RNS.Link(gateway, established_callback=lambda _: opened.set(),
                        closed_callback=lambda _: closed.set())
        while not opened.wait(0.05):
            too_late = docker_waits and time.time() > deadline
            if closed.is_set() or too_late:
                link.teardown()
                RNS.Transport.expire_path(self.address)      # look for a new path next time
                raise Unreachable("the link could not be opened")

        link.identify(self.identity)
        self.link = link
        log(f"link to gateway is up (round trip {link.rtt * 1000:.0f} ms)")
        return link

    def _find_path(self, deadline):
        if RNS.Transport.has_path(self.address):
            return
        RNS.Transport.request_path(self.address)
        while not RNS.Transport.has_path(self.address):
            if time.time() > deadline:
                raise Unreachable("no path to the gateway")
            time.sleep(0.1)

    def _identify_again(self):
        with self.in_use:
            if self.link:
                self.link.identify(self.identity)
        time.sleep(1)

    # ------------------------------------------------------------------ part size

    def adapt_part_size(self, size, seconds):
        """Large parts on a fast link, small ones on LoRa, so that a cut never costs much."""
        was_last_part = size < self.part_size
        if was_last_part and seconds < SECONDS_PER_PART:
            return                           # too small to say anything about the speed
        bytes_per_second = size / max(seconds, 0.001)
        wanted = min(bytes_per_second * SECONDS_PER_PART, self.part_size * 4)
        self.part_size = int(max(MIN_PART, min(MAX_PART, wanted)))
