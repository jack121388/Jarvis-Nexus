"""Window-local replies. Only an explicit save may persist edited answers."""

from copy import deepcopy

from ..i18n import tr
from ..chat import questions
from ..services import local_drafts as storage


class AnswerDrafts:
    def __init__(self, parent):
        self.parent, self.w = parent, parent.w
        self.scope = self.snapshot = self._session = self._api = self._binding = None
        self._records = {}
        self.option_counts = {}
        self._sending = {}
        self.pending = set()
        self.conflicts = set()
        self.read_error = ""
        self.revision = 0

    def _bound(self):
        s = self.w.s
        return (self.scope is not None and s is self._session and s.api is self._api
                and not getattr(s, "_closed", False) and not getattr(s.api, "_closed", False)
                and getattr(s, "_binding", None) == self._binding
                and self.parent.scope == self.scope and self.parent._identity() == self.scope)

    def online(self):
        return (self._bound() and self.parent._online()
                and not getattr(self.w.s, "switching_editor", False))

    @property
    def records(self):
        return self._records if self._bound() else {}

    def available(self):
        return self.online() and (bool(self.read_error) or any(
            key[:2] == (self.w.s.pid, self.w.s.cid) for key in self._records))

    def _touch(self, refresh=True):
        for key in self.option_counts.keys() - self._records.keys():
            del self.option_counts[key]
        self.revision += 1
        if refresh and self._bound():
            self.w.conversation.refresh_answers()

    def load(self, scope):
        if self.scope is not None or scope is None:
            return
        self.scope, self._session, self._api = scope, self.w.s, self.w.s.api
        self._binding = getattr(self._session, "_binding", None)
        try:
            self.reload()
        except ValueError as error:
            self.w.notify(str(error))

    def _saved(self):
        return self.snapshot.records if self.snapshot else {}

    def _consume(self, keys):
        # Do not persist edits to any other answer. Its in-flight receipt can
        # still use the new revision because only these records were removed.
        snapshot = self.snapshot
        saved = {k: v for k, v in self._saved().items() if k not in keys}
        self.snapshot = storage.save_answers(self.scope, snapshot, saved)
        for other, (reply, expected) in self._sending.items():
            if expected is snapshot:
                self._sending[other] = reply, self.snapshot

    def forget_projects(self, projects):
        if self.snapshot is not None and not self.pending:
            try:
                # Merge another window's edits before replacing the saved map.
                self.reload()
            except ValueError as error:
                self.w.notify(str(error))
        keys = self._records.keys() | self._saved().keys() | self.conflicts | self.pending
        removed = {k for k in keys if k[0] in projects}
        if not removed:
            return
        for key in removed:
            self._records.pop(key, None)
            self._sending.pop(key, None)
        self.pending.difference_update(removed)
        self.conflicts.difference_update(removed)
        if removed.intersection(self._saved()):
            try:
                self._consume(removed)
            except storage.DraftError as error:
                self.w.notify(str(error))
        self._touch(refresh=False)

    def changed_drafts(self):
        saved = self._saved()
        return {key: deepcopy(self._records.get(key)) for key in self._records.keys() | saved.keys()
                if self._records.get(key) != saved.get(key)}

    def reload(self):
        if not self.online():
            raise ValueError(tr("请等待原工作区连接"))
        try:
            latest = storage.load_answers(self.scope)
        except storage.DraftError as error:
            self.read_error = str(error)
            self._touch()
            raise
        # Clearing a conflicting local edit keeps the newer saved copy.
        if latest == self.snapshot and not self.read_error and self.conflicts.issubset(self._records):
            return
        if self.pending:
            raise ValueError(tr("本机回答已变化，请等待提交完成后重新核对"))
        # Preserve this window's edits when another window changes the saved
        # answer. Never replace the other version merely by reading it.
        old, edits = self._saved(), self.changed_drafts()
        updated = deepcopy(latest.records)
        conflicts = set()
        for key, edit in edits.items():
            if edit == latest.records.get(key):
                continue
            if key in self.conflicts or old.get(key) != latest.records.get(key):
                # Paging alone must not revive an answer changed or deleted elsewhere.
                if edit is None or key in old and edit == dict(old[key], index=edit["index"]):
                    continue
                conflicts.add(key)
            if edit is None:
                updated.pop(key, None)
            else:
                updated[key] = edit
        changed = {k for k in self._records.keys() | updated.keys() if self._records.get(k) != updated.get(k)}
        if not all(questions.can_forget(self.w, k) for k in changed):
            raise ValueError(tr("请先关闭正在编辑的回答再重新读取"))
        for key in changed:
            questions.forget_draft(self.w, key)
        self._records, self.conflicts = updated, conflicts
        self.snapshot, self.read_error = latest, ""
        self._touch()

    def _remember_form(self, key):
        # The key includes the full ordered question signature. Keep only
        # counts in memory so an old client can still reopen the same file.
        if key not in self.option_counts and questions._live_key(self.w) == key:
            self.option_counts[key] = tuple(
                len(q.get("options") or ()) for q in self.w.s.data["question"]["questions"])

    def get(self, key):
        record = self.records.get(key)
        if record:
            self._remember_form(key)
        return deepcopy(record)

    def update(self, key, record):
        if not key or not self._bound() or questions._live_key(self.w) != key:
            raise ValueError(tr("问题或工作区已变化，请重新核对"))
        if record:
            self._remember_form(key)
        previous = self._records.get(key)
        if record == previous:
            return
        if record is None:
            self._records.pop(key, None)
        else:
            self._records[key] = deepcopy(record)
        if record == self._saved().get(key):
            self.conflicts.discard(key)
        self._touch(not previous or not record or previous["uncertain"] != record["uncertain"])

    def begin(self, key):
        if (not self.online() or self.parent.closing or questions._live_key(self.w) != key
                or key in self.pending or key not in self._records):
            raise ValueError(tr("问题或回答已变化，请核对后再提交"))
        answer = self._records[key] = dict(self._records[key], uncertain=True)
        self._sending[key] = answer, self.snapshot
        self.pending.add(key)
        self._touch()

    def finish(self, key, success, *, rejected=False):
        ticket = self._sending.pop(key, None)
        if not ticket:
            return
        self.pending.remove(key)
        answer, snapshot = ticket
        clean = True
        if rejected and self._bound() and self._records.get(key) is answer:
            self._records[key] = dict(answer, uncertain=False)
        if success and self._bound() and self._records.get(key) is answer:
            # A late reply must not consume a newer save, even with identical text.
            try:
                if key in self.conflicts or self.read_error or self.snapshot is not snapshot:
                    raise ValueError
                if key in self._saved():
                    self._consume({key})
                del self._records[key]
            except ValueError:
                clean = False
                self.w.notify(tr("Jarvis 已收到回答，本机原稿未移除。请核对后再处理。"))
        self._touch()
        return clean

    def remove(self, key):
        if (not self.online() or self.parent.closing or key[:2] != (self.w.s.pid, self.w.s.cid)
                or self.pending or key not in self._records or self.snapshot is None
                or self.read_error or not questions.can_forget(self.w, key)):
            raise ValueError(tr("请先核对原对话与本机回答状态"))
        # Removing this reply must never save other edits in the window.
        saved = dict(self._saved())
        if key not in self.conflicts:
            saved.pop(key, None)
        self.snapshot = storage.save_answers(self.scope, self.snapshot, saved)
        questions.forget_draft(self.w, key)
        self.conflicts.discard(key)
        if key in saved:
            self._records[key] = deepcopy(saved[key])
        else:
            self._records.pop(key, None)
        self._touch()

    def blocking_reason(self):
        if self.pending:
            return tr("回答正在提交，请等待提交结果再退出")
        if questions.composing(self.w):
            return tr("请先完成回答选字，或按 Esc 取消后退出")
        return ""

    def save_issue(self):
        if not self._bound() or self.snapshot is None or self.read_error:
            return self.read_error or tr("请先重新连接原工作区并核对本机回答")
        if self.conflicts:
            return tr("回答已在其他窗口修改，请回到原对话核对")
        return self.blocking_reason()

    def save_drafts(self):
        issue = self.save_issue()
        if issue:
            raise ValueError(issue)
        self.snapshot = storage.save_answers(self.scope, self.snapshot, self._records)
        self._touch()
