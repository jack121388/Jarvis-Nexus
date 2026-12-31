"""Bind a reviewable GitHub source bundle to one immutable workflow attempt."""
from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import dataclass
from hashlib import sha256
from itertools import count
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
import secrets
import struct
import unicodedata

from . import _recipe_sources as sources
from .files_paths import require
from .protocol import ResourceError, ROLES, valid_binding


# Independent of login credentials. A closed dialog may still have an
# in-flight request, so order openings within this desktop process.
_CLIENT = secrets.token_hex(16)
_ATTEMPTS = count(1)
MAX_REVIEW = 35 << 20
CHUNK = 512 << 10
_ID = re.compile("[0-9a-f]{32}")
_STEP = re.compile("[a-zA-Z][a-zA-Z0-9_]{0,31}")
_REVISION = re.compile("[0-9a-f]{40}(?:[0-9a-f]{24})?")
_OWNER = re.compile("[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
_BRANCH = re.compile("[A-Za-z0-9_][A-Za-z0-9_.-]*")
_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", re.I)
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]")
_FIELDS = ("repo", "branch", "commit", "origin", "digest", "role", "owner", "server",
           "root", "recipe", "workflow", "run", "step", "version")
_HEADER = struct.Struct(">4sIH")
_ITEM = struct.Struct(">HI")
_ERRORS = frozenset(("unsupported", "invalid", "changed", "checksum", "busy", "offline",
                     "github_archive_optin", "github_archive_limit", "github_archive_budget",
                     "github_archive_busy",
                     "denied", "io", "limit", "rate_limit", "unavailable", "not_found"))


@dataclass(frozen=True, repr=False)
class SourceReview:
    repo: str
    branch: str
    commit: str
    origin: str
    digest: str
    role: str
    owner: str
    server: str
    root: str
    recipe: str
    workflow: str
    run: str
    step: str
    version: str
    files: tuple

    @property
    def size(self):
        return sum(len(data) for _, data in self.files)


def origin(repo, branch, recipe):
    return sha256("\0".join((repo, branch, recipe.partition("-")[0])).encode("ascii")).hexdigest()


def _metadata(review):
    return {key: getattr(review, key) for key in _FIELDS}


def _common(fields):
    require(all(type(fields[k]) is str for k in _FIELDS))
    repo, branch, recipe = fields["repo"], fields["branch"], fields["recipe"]
    actor, _, name = repo.partition("/")
    require(len(actor) <= 39 and _OWNER.fullmatch(actor)
            and re.fullmatch("[A-Za-z0-9_.-]{1,100}", name) and name not in (".", ".."))
    require(len(branch) <= 128 and ".." not in branch and not branch.startswith("refs/")
            and (not branch or all(_BRANCH.fullmatch(p) and not p.endswith((".lock", "."))
                                   for p in branch.split("/"))))
    require(fields["role"] in ROLES and recipe in sources.RECIPES
            and _REVISION.fullmatch(fields["commit"]) and _STEP.fullmatch(fields["step"])
            and all(_ID.fullmatch(fields[key]) for key in ("workflow", "run", "version")))
    require(all(valid_binding(fields[key]) for key in ("owner", "server", "digest"))
            and fields["origin"] == origin(repo, branch, recipe))
    root = fields["root"]
    windows = fields["role"] == "windows"
    path = (PureWindowsPath if windows else PurePosixPath)(root)
    require(0 < len(root) <= 2048 and root.isprintable() and path.is_absolute()
            and (not windows or re.fullmatch("[a-zA-Z]:", path.drive))
            and not root.startswith("//") and str(path) == root and path.name
            and ".." not in path.parts)


def _member(name, native, nodes):
    require(type(name) is str and name.isprintable() and 1 <= len(name.encode()) <= 1024
            and unicodedata.normalize("NFC", name) == name and not re.search(r'[\\:*?"<>|]', name))
    parts = name.split("/")
    require(len(parts) <= 25 and sources.recipe_file(parts[-1], native))
    # Reject aliases, a file shadowing a parent directory, and names that
    # would be interpreted differently by Windows or a case-folding volume.
    current = ""
    for i, part in enumerate(parts):
        require(part and len(part.encode()) <= 255 and not sources.omitted_name(part)
                and not part.endswith((" ", "."))
                and not _DEVICE.fullmatch(part.partition(".")[0].rstrip(" ")))
        current += "/" + part
        key = current.casefold()
        if i == len(parts) - 1:
            require(key not in nodes)
            nodes[key] = None
        else:
            require(nodes.setdefault(key, current) == current)


def validate_review(review):
    """Validate every byte the user will review and the recipe runner could stage."""
    require(type(review) is SourceReview)
    _common(_metadata(review))
    require(type(review.files) is tuple and 1 <= len(review.files) <= sources.MAX_FILES, "limit")
    native = review.recipe.startswith("cmake-")
    nodes, hashes, size, previous = {}, [], 0, ""
    for item in review.files:
        require(type(item) is tuple and len(item) == 2)
        name, data = item
        _member(name, native, nodes)
        require(len(nodes) <= 8192, "limit")
        require(previous < name and type(data) is bytes)
        previous = name
        size += len(data)
        require(len(data) <= 8 << 20 and size <= sources.MAX_BYTES, "limit")
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            raise ResourceError("unsupported") from None
        require(not _CONTROLS.search(text) and (text.isascii() or all(
            unicodedata.category(c) != "Cf" for c in text)), "unsupported")
        hashes.append((name, sha256(data).digest()))
    require(not native or any(n == "CMakeLists.txt" for n, _ in hashes))
    require(review.recipe != "python-test" or any(
        n.rsplit("/", 1)[-1].startswith("test") for n, _ in hashes))
    require(review.digest == sources.source_digest(hashes), "checksum")
    return review


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def encode_review(review):
    header = _json(_metadata(validate_review(review)))
    require(len(header) <= 32768, "limit")
    parts = [_HEADER.pack(b"JWS1", len(header), len(review.files)), header]
    for name, data in review.files:
        path = name.encode()
        parts.extend((_ITEM.pack(len(path), len(data)), path, data))
    result = b"".join(parts)
    require(len(result) <= MAX_REVIEW, "limit")
    return result


def decode_review(raw):
    require(type(raw) is bytes and _HEADER.size < len(raw) <= MAX_REVIEW)
    try:
        magic, length, count = _HEADER.unpack_from(raw)
        require(magic == b"JWS1" and 0 < length <= 32768 and 1 <= count <= sources.MAX_FILES)
        pos = _HEADER.size + length
        header = raw[_HEADER.size:pos]
        fields = json.loads(header.decode("ascii"))
        require(type(fields) is dict and fields.keys() == set(_FIELDS) and _json(fields) == header)
        items = []
        for _ in range(count):
            width, size = _ITEM.unpack_from(raw, pos)
            pos += _ITEM.size
            require(0 < width <= 1024 and size <= 8 << 20 and pos + width + size <= len(raw))
            name = raw[pos:pos + width].decode("utf-8")
            pos += width
            items.append((name, raw[pos:pos + size]))
            pos += size
        require(pos == len(raw))
        return validate_review(SourceReview(files=tuple(items), **fields))
    except (struct.error, ValueError, TypeError, RecursionError, OverflowError):
        raise ResourceError("invalid") from None


def _target(run, step, role):
    """Capture the immutable plan and the outcome shown to the reviewer."""
    try:
        document = run["definition"]
        event = document["trigger"]
        require(role in ROLES and run["trigger"] == event["kind"] == "github"
                and run["status"] == step["status"] == "waiting_user"
                and step["reason"] in ("recipe_approval", "github_source_mismatch"))
        ident = step["id"]
        require([s for s in run["steps"] if s["id"] == ident] == [step])
        spec, = [s for s in document["steps"] if s["id"] == ident]
        opts = spec["params"]
        require(opts["fetch"] == "github" and role == spec["role"] == step["role"]
                and spec["action"] == step["action"] == opts["recipe"].partition("-")[2])
        report = step["report"]
        count, size = report["source_files"], report["source_bytes"]
        require(type(count) is int and 1 <= count <= sources.MAX_FILES
                and type(size) is int and 0 <= size <= sources.MAX_BYTES)
        repo, branch, recipe = event["repo"], event["branch"], opts["recipe"]
        target = dict(repo=repo, branch=branch, commit=run["github_revision"], role=role,
                      origin=origin(repo, branch, recipe), root=opts["root"], recipe=recipe,
                      workflow=run["workflow"], run=run["id"], step=ident, version=run["version"])
        _common(dict(target, digest="0"*64, owner="0"*64, server="0"*64))
        return target, count, size
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        raise ResourceError("invalid") from None


def can_review(run, step, role):
    try:
        _target(run, step, role)
        return True
    except ResourceError:
        return False


def _reply(reply):
    require(type(reply) is dict)
    if reply.keys() == {"unavailable"}:
        code = reply["unavailable"]
        raise ResourceError(code if type(code) is str and code in _ERRORS else "invalid")


class SourceTransfer:
    """Fail closed on a changed plan, target, revision, archive or stale response."""

    def __init__(self, run, step, role, owner, server, *, cancellable=False):
        target, self._count, self._bytes = _target(run, step, role)
        require(valid_binding(owner) and valid_binding(server), "denied")
        self._target = dict(target, owner=owner, server=server)
        self._keys = {k: target[k] for k in ("run", "version", "step")}
        require(type(cancellable) is bool)
        if cancellable:
            self._keys.update(client=_CLIENT, attempt=next(_ATTEMPTS), review=secrets.token_hex(16))
        self._token = self._hash = ""
        self._raw = bytearray()
        self._review = None
        self.received = self.size = self.wait_ms = 0

    def request(self):
        require(self._review is None)
        if not self._token:
            return dict(self._keys, action="source")
        return dict(self._keys, action="source_read", token=self._token, offset=self.received)

    def cancel_request(self):
        # This can be sent before the first server-generated token arrives.
        if "review" in self._keys:
            return dict(self._keys, action="source_cancel")

    def _checked(self, reply):
        _reply(reply)
        if "review" not in self._keys:
            return reply
        require(reply.get("review") == self._keys["review"], "changed")
        return {k: v for k, v in reply.items() if k != "review"}

    def accept(self, reply):
        reply = self._checked(reply)
        require(self._review is None)
        pending = reply.keys() == {"pending"}
        token = reply.get("pending" if pending else "token")
        require(type(token) is str and _ID.fullmatch(token))
        require(not self._token or self._token == token, "changed")
        self._token = token
        if pending:
            require(not self.received)
            self.wait_ms = 1000
            return None
        self.wait_ms = 0
        require(reply.keys() == {"token", "offset", "size", "sha256", "data"})
        offset, size, digest, data = (reply[k] for k in ("offset", "size", "sha256", "data"))
        require(type(offset) is int and type(size) is int and valid_binding(digest)
                and 0 <= offset == self.received < size <= MAX_REVIEW)
        require(not self.size or (self.size == size and self._hash == digest), "changed")
        width = min(CHUNK, size - offset)
        require(type(data) is str and len(data) == (width + 2) // 3 * 4)
        try:
            chunk = b64decode(data, validate=True)
        except ValueError:
            raise ResourceError("invalid") from None
        require(len(chunk) == width and b64encode(chunk).decode("ascii") == data)
        self.size, self._hash = size, digest
        self._raw.extend(chunk)
        self.received += width
        if self.received < size:
            return None
        require(sha256(self._raw).hexdigest() == digest, "checksum")
        raw, self._raw = self._raw, None
        review = decode_review(bytes(raw))
        require(_metadata(review) == dict(self._target, digest=review.digest)
                and len(review.files) == self._count and review.size == self._bytes, "changed")
        self._review = review
        return review

    def confirm_request(self):
        review = self._review
        require(review is not None)
        return dict(self._keys, action="source_confirm", token=self._token, digest=review.digest,
                    origin=review.origin, commit=review.commit)

    def confirm(self, reply):
        reply = self._checked(reply)
        require(self._review is not None and reply.get("confirmed") is True
                and reply == dict(_metadata(self._review), confirmed=True), "changed")
        return True
