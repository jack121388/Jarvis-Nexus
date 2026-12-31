"""Local GitHub approvals. Keep reviewed frames outside both the project and the RPC surface."""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import re
import time

from . import _workflow_source as wire, protocol
from .files_paths import require


_CAPACITY = 256 << 20


@dataclass(frozen=True)
class SourceProposal:
    session: tuple = field(repr=False)
    review: wire.SourceReview = field(repr=False)
    tools: tuple
    stamp: str
    previous: str
    baseline: tuple | None = field(repr=False)
    baseline_id: str = field(repr=False)


def initialize(db):
    # A new table keeps the legacy UNIQUE(owner,server,root,recipe) intact.
    # An older client therefore cannot use a revision grant for a local run.
    db.execute("""CREATE TABLE IF NOT EXISTS recipe_sources (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, server TEXT NOT NULL,
        root TEXT NOT NULL, recipe TEXT NOT NULL, origin TEXT NOT NULL,
        revision TEXT NOT NULL, digest TEXT NOT NULL, stamp TEXT NOT NULL,
        files INTEGER NOT NULL, approved INTEGER NOT NULL, repo TEXT NOT NULL,
        branch TEXT NOT NULL, size INTEGER NOT NULL, frame_sha TEXT NOT NULL,
        frame BLOB NOT NULL,
        UNIQUE(owner,server,root,recipe,origin,revision,digest))""")


def count(db, session):
    return db.execute("""SELECT (SELECT count(*) FROM grants WHERE owner=? AND server=?)
                      + (SELECT count(*) FROM recipe_sources WHERE owner=? AND server=?)""",
                      session[:2] * 2).fetchone()[0]


def _scope(session, root, recipe):
    return (*session[:2], root, recipe)


def grant(db, session, root, recipe, pin):
    return db.execute("""SELECT id,stamp,digest,frame_sha,EXISTS(
        SELECT 1 FROM artifact_opt_in WHERE grant_id=recipe_sources.id) AS retain
        FROM recipe_sources WHERE owner=? AND server=? AND root=? AND recipe=?
        AND origin=? AND revision=? AND digest=?""",
        (*_scope(session, root, recipe), pin["origin"], pin["commit"], pin["digest"])).fetchone()


def latest(db, review):
    prior = db.execute("""SELECT id FROM recipe_sources WHERE owner=? AND server=?
        AND root=? AND recipe=? AND origin=? ORDER BY rowid DESC LIMIT 1""",
        (review.owner, review.server, review.root, review.recipe, review.origin)).fetchone()
    return prior["id"] if prior else ""


def previous(db, session, review):
    pin = {"origin": review.origin, "commit": review.commit, "digest": review.digest}
    row = grant(db, session, review.root, review.recipe, pin)
    return row["id"] if row else ""


def local_entries(db, session):
    rows = db.execute("""SELECT id,root,recipe,digest,files,approved,repo,branch,revision,origin,size
        FROM recipe_sources WHERE owner=? AND server=? ORDER BY approved DESC,id LIMIT 65""",
        session[:2])
    for r in rows:
        require(type(r["repo"]) is str and re.fullmatch(r"[-A-Za-z0-9_.]{1,39}/[-A-Za-z0-9_.]{1,100}", r["repo"])
                and type(r["branch"]) is str and re.fullmatch(r"[-A-Za-z0-9_./]{0,128}", r["branch"])
                and type(r["revision"]) is str and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", r["revision"])
                and protocol.valid_binding(r["origin"]) and type(r["size"]) is int
                and 0 <= r["size"] <= wire.MAX_REVIEW, "io")
        row = {k: r[k] for k in ("id", "root", "recipe", "digest", "files", "approved")}
        row["source"] = {"repo": r["repo"], "branch": r["branch"], "origin": r["origin"],
                         "commit": r["revision"], "bytes": r["size"]}
        yield row


def load(db, session, role, root, recipe, origin, grant_id):
    row = db.execute("""SELECT frame,frame_sha,revision,digest,repo,branch,files,size
        FROM recipe_sources WHERE id=? AND owner=? AND server=? AND root=? AND recipe=?
        AND origin=? AND typeof(frame)='blob' AND length(frame) BETWEEN 1 AND ?""",
        (grant_id, *_scope(session, root, recipe), origin, wire.MAX_REVIEW)).fetchone()
    require(row and sha256(row["frame"]).hexdigest() == row["frame_sha"], "changed")
    review = wire.decode_review(row["frame"])
    require(review.role == role and (review.owner, review.server) == session[:2]
            and review.root == root and review.recipe == recipe and review.origin == origin
            and review.commit == row["revision"] and review.digest == row["digest"]
            and review.repo == row["repo"] and review.branch == row["branch"]
            and len(review.files) == row["files"] and review.size == row["size"], "changed")
    return review, row["frame_sha"]


def baseline(db, session, role, review):
    key = latest(db, review)
    if not key:
        return "", None
    prior, _ = load(db, session, role, review.root, review.recipe, review.origin, key)
    hashes = tuple((path, sha256(data).hexdigest()) for path, data in prior.files)
    return key, (prior.commit, prior.digest, hashes)


def insert(db, grant_id, proposal, frame):
    r = proposal.review
    used = db.execute("SELECT coalesce(sum(length(frame)),0) FROM recipe_sources").fetchone()[0]
    require(0 <= used <= _CAPACITY - len(frame), "limit")
    db.execute("""INSERT INTO recipe_sources (id, owner, server, root, recipe, origin, revision,
            digest, stamp, files, approved, repo, branch, size, frame_sha, frame)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (grant_id, r.owner, r.server, r.root, r.recipe, r.origin, r.commit, r.digest,
             proposal.stamp, len(r.files), int(time.time()), r.repo, r.branch, r.size,
             sha256(frame).hexdigest(), frame))
