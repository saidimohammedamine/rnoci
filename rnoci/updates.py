"""Tag updates: what they look like on the air, and what to do when one arrives.

An update says "this tag now points to this digest". Updates travel inside the announce that the
gateway sends to the whole mesh. Reticulum signs announces and checks the signature on arrival.
"""

import os
import shlex
import subprocess

from RNS.vendor import umsgpack

from rnoci.common import APP_NAME, is_digest, is_name, is_tag, log

FORMAT = 1
MAX_SIZE = 200                               # keeps the announce inside one 500 byte packet


def pack_updates(updates):
    """Pack the newest updates that fit. `updates` maps (repo, tag) to (digest, time)."""
    newest_first = sorted(updates.items(), key=lambda item: item[1][1], reverse=True)
    chosen = []
    packed = umsgpack.packb([FORMAT, chosen])
    for (repo, tag), (digest, when) in newest_first:
        raw_digest = bytes.fromhex(digest.removeprefix("sha256:"))
        chosen.append([repo, tag, raw_digest, when])
        candidate = umsgpack.packb([FORMAT, chosen])
        if len(candidate) > MAX_SIZE:
            break
        packed = candidate
    return packed


def unpack_updates(data):
    """Return a list of (repo, tag, digest, time), leaving out anything that looks wrong."""
    version, entries = umsgpack.unpackb(data)
    if version != FORMAT:
        return []
    updates = []
    for repo, tag, raw_digest, when in entries:
        digest = "sha256:" + raw_digest.hex()
        if is_name(repo) and is_tag(tag) and is_digest(digest):
            updates.append((repo, tag, digest, when))
    return updates


class UpdateListener:
    """Prints every new update from our gateway and runs a command for it."""

    aspect_filter = f"{APP_NAME}.gateway"    # Reticulum only calls us for these announces

    def __init__(self, gateway_address, command=None):
        self.gateway = bytes.fromhex(gateway_address)
        self.command = command
        self.latest = {}                     # (repo, tag) -> time of the newest update

    def received_announce(self, destination_hash, announced_identity, app_data):
        if destination_hash != self.gateway or not app_data:
            return
        try:
            for update in unpack_updates(app_data):
                self.handle(*update)
        except Exception as error:
            log(f"ignored an update that could not be read: {error!r}")

    def handle(self, repo, tag, digest, when):
        if when <= self.latest.get((repo, tag), 0):
            return                           # a repeat, or an old one
        self.latest[(repo, tag)] = when
        log(f"UPDATE {repo}:{tag} -> {digest}")
        if self.command:
            environment = dict(os.environ, RNOCI_REPO=repo, RNOCI_TAG=tag, RNOCI_DIGEST=digest)
            subprocess.Popen(shlex.split(self.command), env=environment)
