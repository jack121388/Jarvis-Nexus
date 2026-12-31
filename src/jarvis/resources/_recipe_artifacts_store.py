"""Private result storage in the same transaction as the immutable command receipt."""
from __future__ import annotations

from hashlib import sha256
import json
import time

from . import _recipe_artifacts as wire
from .files_paths import require
from .protocol import ResourceError


def initialize(db, *, enable=False):
    # The first explicit opt-in upgrades a pre-vault database. Never vacuum
    # inside a receipt transaction or for an ordinary read/status request.
    if enable and db.execute("PRAGMA auto_vacuum").fetchone()[0] != 1:
        db.execute("PRAGMA auto_vacuum=FULL")
        if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 1:
            db.execute("VACUUM")
        require(db.execute("PRAGMA auto_vacuum").fetchone()[0] == 1, "io")
    db.execute("CREATE TABLE IF NOT EXISTS artifact_opt_in (grant_id TEXT PRIMARY KEY)")
    db.execute("""CREATE TABLE IF NOT EXISTS artifact_sets (
        receipt TEXT PRIMARY KEY, ticket TEXT NOT NULL, grant_id TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT 'not_found', created INTEGER NOT NULL DEFAULT 0,
        expires INTEGER NOT NULL DEFAULT 0, size INTEGER NOT NULL DEFAULT 0, manifest TEXT)""")
    db.execute("""CREATE INDEX IF NOT EXISTS artifact_active ON artifact_sets(created)
                  WHERE size>0""")
    db.execute("""CREATE TABLE IF NOT EXISTS artifact_blocks (
        receipt TEXT, item TEXT, part INTEGER, sha TEXT NOT NULL, payload BLOB NOT NULL,
        PRIMARY KEY(receipt,item,part)) WITHOUT ROWID""")


def reserve(db, receipt, ticket, grant):
    # No opt-in is inherited by a subsequent approval, even for identical code.
    db.execute("INSERT INTO artifact_sets(receipt,ticket,grant_id) VALUES(?,?,?)",
               (receipt, ticket, grant["id"] if grant["retain"] else ""))


def match(db, receipt, ticket):
    row = db.execute("SELECT ticket FROM artifact_sets WHERE receipt=?", (receipt,)).fetchone()
    require(row is None or row["ticket"] == ticket, "changed")


def _retire(db, receipt):
    # Keep the receipt and its scope. Quota eviction or a manual purge cannot
    # make a command runnable again, nor can a future grant recover its data.
    db.execute("DELETE FROM artifact_blocks WHERE receipt=?", (receipt,))
    db.execute("""UPDATE artifact_sets SET manifest=NULL, created=0, expires=0,
                  size=0, reason='expired' WHERE receipt=?""", (receipt,))


def clear(db, grant_id, *, revoke=False):
    active = db.execute("SELECT receipt FROM artifact_sets WHERE size>0 AND grant_id=?",
                        (grant_id,)).fetchall()
    for row in active:
        _retire(db, row["receipt"])
    if revoke:
        db.execute("DELETE FROM artifact_opt_in WHERE grant_id=?", (grant_id,))
    return len(active)


def prune(db):
    """Lazy, durable collection on access. Also handle revocation by an older CLI."""
    now = int(time.time())
    stale = """SELECT receipt FROM artifact_sets AS s WHERE size>0 AND
        (expires<=? OR created>? OR NOT EXISTS (
            SELECT 1 FROM artifact_opt_in AS a WHERE a.grant_id=s.grant_id AND
            (EXISTS (SELECT 1 FROM grants WHERE id=a.grant_id) OR
             EXISTS (SELECT 1 FROM recipe_sources WHERE id=a.grant_id))))"""
    if db.execute(stale, (now, now)).fetchone() is None:
        return
    db.execute("BEGIN IMMEDIATE")
    for row in db.execute(stale, (now, now)).fetchall():
        _retire(db, row["receipt"])
    db.execute("DELETE FROM artifact_opt_in WHERE NOT EXISTS "
               "(SELECT 1 FROM grants WHERE id=grant_id) AND NOT EXISTS "
               "(SELECT 1 FROM recipe_sources WHERE id=grant_id)")
    db.commit()


def summary(db, grant_id):
    enabled = db.execute("SELECT 1 FROM artifact_opt_in WHERE grant_id=?", (grant_id,)).fetchone()
    groups, size, expires = db.execute("""SELECT count(*),coalesce(sum(size),0),coalesce(min(expires),0)
        FROM artifact_sets WHERE size>0 AND grant_id=?""", (grant_id,)).fetchone()
    return dict(enabled=bool(enabled), groups=groups, bytes=size, expires=expires)


def _block_digest(item, index, block):
    # The item id includes the complete file digest, receipt context and
    # registration pair. Swapped rows cannot pass as the requested range.
    digest = sha256(wire.encoded(["jarvis.block.v1", item["id"], index, len(block)]))
    digest.update(block)
    return digest.hexdigest()


def publish(db, receipt, capture, manifest, live):
    if capture.limited:
        db.execute("UPDATE artifact_sets SET reason='limit' WHERE receipt=?", (receipt,))
        return
    rows = db.execute("SELECT receipt,size FROM artifact_sets WHERE size>0 ORDER BY created,rowid "
                      "LIMIT ?", (wire.MAX_GROUPS + 1,)).fetchall()
    require(len(rows) <= wire.MAX_GROUPS and all(0 < r["size"] <= wire.MAX_BYTES for r in rows), "io")
    total = sum(r["size"] for r in rows)
    while len(rows) >= wire.MAX_GROUPS or total + capture.total > wire.CAPACITY:
        live()
        row = rows.pop(0)
        _retire(db, row["receipt"])
        total -= row["size"]
    for item, chunks in capture.entries:
        for index, block in enumerate(chunks):
            live()
            db.execute("INSERT INTO artifact_blocks VALUES(?,?,?,?,?)",
                       (receipt, item["id"], index, _block_digest(item, index, block), block))
    payload = wire.encoded(manifest)
    require(len(payload) <= 65536, "verification")
    updated = db.execute("""UPDATE artifact_sets SET reason='',created=?,expires=?,size=?,manifest=?
                            WHERE receipt=? AND size=0 AND grant_id<>''""",
                         (manifest["created"], manifest["expires"], capture.total,
                          payload.decode(), receipt))
    require(updated.rowcount == 1, "verification")
    live()


def _read(db, receipt, params, item):
    offset, limit = params["offset"], params["limit"]
    size = item["size"]
    require(offset < size)
    end = min(size, offset + limit)
    data = bytearray()
    # An unaligned request touches at most two independently verified blocks.
    for part in range(offset // wire.CHUNK, (end - 1) // wire.CHUNK + 1):
        start = part * wire.CHUNK
        length = min(wire.CHUNK, size - start)
        row = db.execute("""SELECT sha,payload FROM artifact_blocks WHERE receipt=? AND
                            item=? AND part=? AND length(payload)=?""",
                         (receipt, item["id"], part, length)).fetchone()
        require(row and type(row["payload"]) is bytes and len(row["payload"]) == length
                and _block_digest(item, part, row["payload"]) == row["sha"]
                and (size > wire.CHUNK or sha256(row["payload"]).hexdigest() == item["sha256"]), "io")
        data.extend(row["payload"][max(offset - start, 0):end - start])
    require(len(data) == end - offset, "io")
    return dict(version=wire.VERSION, id=item["id"], offset=offset, size=size,
                sha256=item["sha256"]), bytes(data)


def fetch(db, receipt, params, owner, server, grant, checks):
    row = db.execute("""SELECT ticket,grant_id,reason,created,expires,size,
                        CASE WHEN length(manifest)<=65536 THEN manifest END AS manifest
                        FROM artifact_sets WHERE receipt=?""", (receipt,)).fetchone()
    require(row, "not_found")
    require(row["ticket"] == wire.ticket(params, owner, server), "changed")
    require(row["grant_id"], "not_found")
    require(grant and grant["retain"] and grant["id"] == row["grant_id"], "denied")
    if row["reason"]:
        require(row["reason"] in ("limit", "expired", "not_found"), "io")
        raise ResourceError(row["reason"])
    require(type(row["manifest"]) is str and 0 < row["size"] <= wire.MAX_BYTES, "io")
    require(row["created"] <= int(time.time()) < row["expires"], "expired")
    manifest = json.loads(row["manifest"])
    size = wire.validate_manifest(manifest, params, owner, server, checks, grant["digest"])
    require(row["size"] == size and row["created"] == manifest["created"]
            and row["expires"] == manifest["expires"]
            and wire.encoded(manifest).decode() == row["manifest"], "io")
    if "id" in params:
        item = next((i for i in manifest["items"] if i["id"] == params["id"]), None)
        require(item is not None, "not_found")
        result = _read(db, receipt, params, item)
    else:
        result = manifest, b""
    require(row["created"] <= int(time.time()) < row["expires"]
            and db.execute("SELECT 1 FROM artifact_sets WHERE receipt=? AND size>0 AND expires=?",
                           (receipt, row["expires"])).fetchone(), "expired")
    return result
