"""Settings and small helpers that both sides use."""

import hashlib
import json
import os
import re
import time

import RNS

APP_NAME = "rnoci"

# A Reticulum request holds a little less than 1 MiB.
MAX_PART = 1_000_000
MIN_PART = 4_096

# Docker gives up when a registry stays silent for 30 seconds, so answer well before that.
ANSWER_WITHIN = 18

# Names that a registry accepts. Everything that comes from outside is checked against these.
NAME = r"[a-z0-9]+(?:(?:\.|__?|-+|/)[a-z0-9]+)*"
TAG = r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}"
DIGEST = r"sha256:[0-9a-f]{64}"

# The parts of the registry API that rnoci understands.
MANIFEST_URL = re.compile(rf"/v2/({NAME})/manifests/({DIGEST}|{TAG})")
BLOB_URL = re.compile(rf"/v2/({NAME})/blobs/({DIGEST})")
UPLOAD_URL = re.compile(rf"/v2/({NAME})/blobs/uploads/([0-9a-f]{{32}})?")
LIST_URL = re.compile(rf"/v2/(?:_catalog|{NAME}/tags/list|{NAME}/referrers/{DIGEST})")


def is_digest(text):
    return re.fullmatch(DIGEST, text) is not None


def is_name(text):
    return re.fullmatch(NAME, text) is not None


def is_tag(text):
    return re.fullmatch(TAG, text) is not None


def log(message):
    print(time.strftime("%H:%M:%S"), message, flush=True)


def short(digest):
    """sha256:0123456789ab... is enough to recognise a layer in the log."""
    return digest[:19]


def human_size(size):
    if size < 1000:
        return f"{size} B"
    for unit in ("KB", "MB"):
        size /= 1000
        if size < 1000:
            return f"{size:.1f} {unit}"
    return f"{size / 1000:.1f} GB"


def error_text(answer):
    """The readable part of a registry's error answer."""
    text = answer.decode(errors="replace")
    try:
        return "; ".join(error["message"] for error in json.loads(text)["errors"])
    except (ValueError, KeyError, TypeError):
        return text


def digest_of(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def digest_of_file(path):
    checksum = hashlib.sha256()
    with open(path, "rb") as file:
        while block := file.read(1 << 20):
            checksum.update(block)
    return "sha256:" + checksum.hexdigest()


def file_size(path):
    """Size of a file, or 0 when it does not exist yet."""
    try:
        return os.path.getsize(path)
    except FileNotFoundError:
        return 0


def move_into_place(temporary, final):
    """Rename only after the data is on disk, so a power cut cannot leave a broken file."""
    with open(temporary, "rb+") as file:
        os.fsync(file.fileno())
    os.replace(temporary, final)


def load_identity(path):
    """Load the key pair of this machine, or create it the first time."""
    if os.path.isfile(path):
        identity = RNS.Identity.from_file(path)
        if identity is None:
            raise SystemExit(f"Could not read the identity file {path}")
        return identity

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    identity = RNS.Identity()
    previous_umask = os.umask(0o077)         # only the owner may read the private key
    try:
        identity.to_file(path)
    finally:
        os.umask(previous_umask)
    return identity
