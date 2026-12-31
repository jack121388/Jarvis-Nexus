"""Explicit activation and scoped use of bundled adapters and local templates."""
from __future__ import annotations

import json
import threading
import time

from . import adapters, manifest as spec, plugin_host_worker
from .manifest import PluginError, SAMPLE_MANIFEST, SAMPLE_MANIFEST_V2
from .plugin_host_store import Record, Store

__all__ = ("PluginHost", "PluginError", "SAMPLE_MANIFEST", "SAMPLE_MANIFEST_V2")

_BUSY = "插件正在运行或调用过于频繁，请稍后重试。"
_CANCELLED = "已取消"
_VERSION = "更新时请使用更高的版本号。"
_RATE_LOCK = threading.Lock()
_LAST_CALL = {}


def _builtin(key):
    entry = next((item for item in adapters.catalog() if item["id"] == key), None)
    spec.require(entry is not None, spec.CHANGED)
    return entry


def _definition(record):
    spec.require(record is not None and not record.invalid, spec.CHANGED)
    item = spec.describe(spec.parse(record.manifest)) if record.manifest else _builtin(record.id)
    spec.require(record.id == item["id"] and record.version == item["version"]
                 and record.fingerprint == spec.fingerprint(item)
                 and set(record.grants) <= set(item["scopes"]), spec.CHANGED)
    return item


def _unavailable(record, reason=spec.CHANGED):
    """Allow removal of a withdrawn adapter or an unreadable definition."""
    action = dict(id="unavailable", name="不可用", scopes=[], fields=[])
    custom = record.id.startswith("local.")
    return dict(id=record.id, name=record.id, description=reason, actions=[] if custom else [action],
                version="", scopes=[], installed=True, installed_version=record.version,
                enabled=False, grants=[], custom=custom, update_available=False,
                revision=record.revision, unavailable=True)


def _status(item, record):
    spec.require(record is None or not record.invalid, spec.CHANGED)
    custom = item["id"].startswith("local.")
    current = bool(record and record.version == item["version"]
                   and record.fingerprint == spec.fingerprint(item)
                   and set(record.grants) <= set(item["scopes"]))
    upgrade = bool(record and (spec.version(item["version"]) > spec.version(record.version)
                               or not custom and record.version == item["version"] and not current))
    return dict(item, installed=bool(record), installed_version=record.version if record else "",
                enabled=bool(current and record.enabled), grants=list(record.grants) if current else [],
                custom=custom, update_available=upgrade, revision=record.revision if record else "")


class PluginHost:
    """Use one instance per page. Run is blocking and belongs on a worker thread."""

    def __init__(self, root=None, *, scope):
        self._store = Store(root, scope)
        self._closed = threading.Event()
        self._active = threading.Lock()

    def close(self):
        self._closed.set()

    def _check(self, cancel=None):
        spec.require(not self._closed.is_set() and (cancel is None or not cancel.is_set()), _CANCELLED)

    def catalog(self):
        self._check()
        with self._store.open() as db:
            installed = self._store.records(db)
        items = []
        for item in adapters.catalog():
            record = installed.pop(item["id"], None)
            if record and (record.invalid or spec.version(record.version) > spec.version(item["version"])):
                items.append(_unavailable(record))
            else:
                items.append(_status(item, record))
        for record in installed.values():
            try:
                items.append(_status(_definition(record), record))
            except PluginError as exc:
                reason = spec.INCOMPATIBLE if str(exc) == spec.INCOMPATIBLE else spec.CHANGED
                items.append(_unavailable(record, reason))
        return items

    def manifest(self, key):
        self._check()
        with self._store.open() as db:
            row = self._store.get(db, key)
        spec.require(row and row.manifest, spec.CHANGED)
        _definition(row)
        pretty = json.dumps(spec.parse(row.manifest), ensure_ascii=False, indent=2)
        return pretty if len(pretty.encode()) <= spec.MAX_MANIFEST else row.manifest

    def preview(self, raw):
        self._check()
        item = spec.describe(spec.parse(raw))
        with self._store.open() as db:
            return _status(item, self._store.get(db, item["id"]))

    def _install(self, item, raw, update, revision):
        self._check()
        row = Record(item["id"], item["version"], spec.fingerprint(item), raw)
        with self._store.open(write=True) as db:
            old = self._store.get(db, row.id, revision)
            spec.require(type(update) is bool and update == bool(old), spec.CHANGED)
            if old:
                spec.require(_status(item, old)["update_available"], _VERSION)
            # Even if the version change appears harmless, never copy approval.
            self._check()
            self._store.save(db, row)

    def install(self, key, *, revision=None):
        self._install(_builtin(key), "", False, revision)

    def update(self, key, *, revision=None):
        self._install(_builtin(key), "", True, revision)

    def install_manifest(self, raw, update=False, *, revision=None):
        data = spec.parse(raw)
        self._install(spec.describe(data), spec.encode(data).decode(), update, revision)

    def uninstall(self, key, *, revision=None):
        self._check()
        with self._store.open(write=True) as db:
            spec.require(self._store.get(db, key, revision) is not None, spec.CHANGED)
            self._check()
            self._store.remove(db, key)

    def set_enabled(self, key, enabled, *, revision=None):
        self._check()
        spec.require(type(enabled) is bool, spec.DENIED)
        with self._store.open(write=True) as db:
            row = self._store.get(db, key, revision)
            _definition(row)
            self._check()
            self._store.save(db, row.changed(enabled=enabled))

    def set_grants(self, key, grants, *, revision=None):
        self._check()
        spec.require(isinstance(grants, list) and all(isinstance(s, str) for s in grants), spec.DENIED)
        selected = tuple(grants)
        with self._store.open(write=True) as db:
            row = self._store.get(db, key, revision)
            item = _definition(row)
            spec.require(len(set(selected)) == len(selected) and set(selected) <= set(item["scopes"]), spec.DENIED)
            self._check()
            self._store.save(db, row.changed(grants=selected))

    def run(self, key, action_id, values, cancel=None, *, revision=None, save_to=None):
        self._check(cancel)
        spec.require(self._active.acquire(blocking=False), _BUSY)
        try:
            with self._store.open() as db:
                row = self._store.get(db, key, revision)
            item = _definition(row)
            spec.require(row.enabled, spec.DENIED)
            spec.require(type(values) is dict, spec.INPUT)
            values = values.copy()
            grants = list(row.grants)
            action = spec.validate(item, action_id, values, grants)
            spec.destination(action, save_to)

            def check():
                self._check(cancel)
                spec.require(self._store.current(row), spec.CHANGED)
                self._check(cancel)

            check()
            if save_to is not None:
                from . import plugin_workbook
                spec.require((key, action_id) == ("office", "workbook"), spec.DENIED)
                target = plugin_workbook.prepare(save_to, values["file"], self._store.path.parent.parent)
            if not row.manifest:
                with _RATE_LOCK:
                    now = time.monotonic()
                    spec.require(key not in _LAST_CALL or now - _LAST_CALL[key] >= 1, _BUSY)
                    _LAST_CALL[key] = now
            request = dict(id=key, action=action_id, values=values, grants=grants,
                           fingerprint=row.fingerprint, manifest=row.manifest or None)
            result = plugin_host_worker.invoke(request, check)
            check()
            if save_to is not None:
                spec.require(isinstance(result, tuple) and len(result) == 2 and type(result[0]) is str, spec.FAILED)
                result, payload = result

                def commit(publish):
                    # A grant change cannot commit between the last revision
                    # check and the no-replace rename. Never lock on conversion.
                    with self._store.open(write=True) as db:
                        spec.require(self._store.get(db, key) == row, spec.CHANGED)
                        self._check(cancel)
                        publish()

                plugin_workbook.save(target, payload, check, commit)
            spec.require(type(result) is str, spec.FAILED)
            return result
        finally:
            self._active.release()
