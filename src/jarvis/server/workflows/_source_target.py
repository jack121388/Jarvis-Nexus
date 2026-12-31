"""Resolve a source review strictly from a waiting, unsent workflow step."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from types import SimpleNamespace

from ...resources import _workflow_source as wire
from ...resources.files_paths import require
from ...resources.protocol import ResourceError
from . import _github_snapshot as github, steps
from .store import github_revision, journal_object, matches
from .validation import document, identifier, roles, validate


@dataclass(frozen=True)
class Target:
    fields: dict
    pins: dict
    snapshot: dict
    generation: str
    key: str
    sequence: int
    large: bool = False

    def read(self, allowed):
        require(allowed(), "denied")
        data = self.fields
        files = github.review_files(data["repo"], data["commit"], data["recipe"],
                                    self.snapshot, allowed, large=self.large)
        require(allowed(), "denied")
        return wire.validate_review(wire.SourceReview(files=files, **data))


def _resolve(flow, run, row, role, current, version):
    require(role in ("mac", "windows", "server") and row["role"] == role
            and run["owner"] == flow["owner"] and flow["owner"] in ("mac", "windows"), "denied")
    pins = journal_object(run["pins"])
    require(pins and {role, "server", flow["owner"]} <= pins.keys() and matches(pins, current),
            "denied")
    require(flow["latest"] == run["id"] and run["workflow"] == flow["id"]
            and flow["reason"] != "changed" and run["reason"] != "changed"
            and all(flow[k] == run[k] for k in ("pins", "generation", "definition"))
            and (version is None or version == run["version"])
            and run["trigger"] == flow["trigger"] == "github"
            and run["status"] == row["status"] == "waiting_user"
            and row["reason"] in ("github_source_mismatch", "recipe_approval")
            and not run["control"] and not row["lease"]
            and run["ended"] is None and row["ended"] is None, "changed")
    definition = validate(json.loads(run["definition"]))
    require(document(definition) == run["definition"] and roles(definition) <= pins.keys(), "changed")
    spec, = [s for s in definition["steps"] if s["id"] == row["id"]]
    event, opts = definition["trigger"], spec["params"]
    require(row["action"] == spec["action"] and spec["action"] in ("build", "test")
            and opts.get("fetch") == "github" and role == spec["role"], "changed")
    state = journal_object(row["checkpoint"])
    sequence, sent = steps.recipe_checkpoint(state, True)
    # Never let a missing or damaged journal turn a lookup into a network call.
    require(not sent and type(state.get("snapshot")) is dict, "changed")
    ctx = SimpleNamespace(step=spec, trigger=event, github_revision=github_revision(run))
    snapshot = github.for_step(ctx, state["snapshot"], lambda: False)
    report = journal_object(row["report"])
    require(report == dict(source_files=snapshot["files"], source_bytes=snapshot["bytes"])
            and all(type(n) is int for n in report.values()), "changed")
    fields = dict(repo=event["repo"], branch=event["branch"], commit=snapshot["commit"],
                  origin=snapshot["origin"], digest=snapshot["digest"], role=role,
                  owner=pins[role], server=pins["server"], root=opts["root"], recipe=opts["recipe"],
                  workflow=identifier(flow["id"]), run=identifier(run["id"]), step=row["id"],
                  version=identifier(run["version"]))
    return Target(fields, pins, snapshot, identifier(run["generation"]), identifier(row["key"]),
                  sequence, event.get("large_archive") is True)


def lookup(db, current, role, run, step, version=None):
    """The caller holds Store.lock or a read transaction during this lookup."""
    require(type(step) is str and re.fullmatch("[a-zA-Z][a-zA-Z0-9_]{0,31}", step))
    try:
        data = db.execute("""
            SELECT r.*,g.revision AS github_revision FROM workflow_runs r
            LEFT JOIN workflow_github_revisions g ON g.run=r.id WHERE r.id=?
        """, (identifier(run),)).fetchone()
        require(data is not None, "not_found")
        flow = db.execute("SELECT * FROM workflows WHERE id=?", (data["workflow"],)).fetchone()
        row = db.execute("SELECT * FROM workflow_steps WHERE run=? AND id=?", (run, step)).fetchone()
        require(flow is not None and row is not None, "not_found")
        return _resolve(flow, data, row, role, current, version)
    except (ValueError, IndexError, TypeError, KeyError, RecursionError, github.Failure):
        raise ResourceError("changed") from None
    except ResourceError as exc:
        if exc.code == "uncertain":
            raise ResourceError("changed") from None
        raise
