"""Resume unsent text only in its original editor on this device."""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QMessageBox
from shiboken6 import isValid

from ..i18n import bind, tr
from ..services import local_drafts as storage
from ..services.session import project_ids
from .answer_drafts import AnswerDrafts


class LocalDrafts:
    def __init__(self, window):
        self.w = window
        self.scope = self.snapshot = None
        self._session = self._api = None
        self.closing = False
        self._restored = {}
        self._checked = None
        self._skipped = set()
        self._cleanup_key = None
        self.answers = AnswerDrafts(self)
        self._first_index = True
        self._pending_prune = None
        self._removed_projects = set()
        window.s.projects_removed.connect(self._projects_removed)

    def _projects_removed(self, projects, _chats):
        self.w.compose.forget_projects(projects)
        self._removed_projects.update(projects)

    def _prune_projects(self):
        if self._first_index:
            # The first state request predates the local draft read. A second
            # window may have created and saved a new project in between.
            s = self.w.s
            if self._pending_prune and s.state_applied <= self._pending_prune[0]:
                return
            live = project_ids(s.data)
            if live is None:
                return
            if self._pending_prune is None:
                missing = {key[0] for snapshot in (self.snapshot, self.answers.snapshot) if snapshot
                           for key in snapshot.records if key[0] not in live}
                if missing:
                    self._pending_prune = s.state_started, missing
                    s.refresh()
                    return
            else:
                # Only confirm the IDs seen before this request was issued.
                self._removed_projects.update(self._pending_prune[1] - live)
                self._pending_prune = None
            self._first_index = False
        if not self._removed_projects:
            return
        removed, self._removed_projects = self._removed_projects, set()
        self._restored = {k: v for k, v in self._restored.items() if k[0] not in removed}
        self._skipped = {k for k in self._skipped if k[0] not in removed}
        if self._cleanup_key and self._cleanup_key[0] in removed:
            self._cleanup_key = None
        self.answers.forget_projects(removed)
        self._reload()
        if self.snapshot:
            keys = [k for k in self.snapshot.records if k[0] in removed]
            if keys:
                try:
                    self.snapshot = storage.consume(self.scope, self.snapshot, keys)
                except storage.DraftError as error:
                    self.w.notify(str(error))

    def _identity(self, state=None):
        s = self.w.s
        if self.w._locked or getattr(s, "authorization_lost", False):
            return None
        return self._scope(state)

    def _scope(self, state=None):
        s = self.w.s
        if self.w._closed or self._api is not None and (self._api is not s.api or self._session is not s):
            return None
        if state is None:
            state = s.data
        try:
            # The address in settings can already point to a different server.
            base = getattr(getattr(s, "api", None), "base", "")
            return storage.scope(base, state.get("device"), state.get("initialProject"))
        except storage.DraftError:
            return None

    def _online(self):
        return (self.w.s.online and not self.w.s.loading and self.scope is not None
                and self._identity() == self.scope)

    def _reload(self):
        try:
            if self.snapshot is None or not storage.is_current(self.scope, self.snapshot):
                self.snapshot = storage.load(self.scope)
        except storage.DraftError as error:
            self.snapshot = None
            self.w.notify(str(error))

    def saved_keys(self):
        if self.snapshot is None or self._identity() != self.scope:
            return frozenset()
        return frozenset(self.snapshot.records.keys() - self._restored.keys() - self._skipped)

    def can_attach(self, key):
        """Another window may have saved in the new chat before its first receipt arrived."""
        if not self._online() or not self._active(key):
            return False
        self._reload()
        return self.snapshot is not None and key not in self.snapshot.records

    def _active(self, key):
        pid, cid = key
        state = self.w.s.data
        if not pid or sum(p["id"] == pid for p in state["projects"]) != 1:
            return False
        if not cid:
            return True
        chats = [c for c in state["chats"] if c["id"] == cid]
        return len(chats) == 1 and chats[0]["project"] == pid and not chats[0]["archived"]

    def refresh(self):
        s, editor = self.w.s, self.w.compose
        if self._cleanup_key is not None:
            self._schedule_warning()
        key = s.pid, s.cid
        visit = key, s.navigation
        if self.scope is None and s.online and not s.loading:
            self.scope = self._identity()
            if self.scope is not None:
                self._session, self._api = s, s.api
                self._reload()
                self._checked = visit
                self.w.workspace.review.git.load_drafts(self.scope)
                self.answers.load(self.scope)
        if (self._first_index or self._removed_projects) and self._online():
            self._prune_projects()
        if (self.closing or self.scope is None or key in self._restored or key in self._skipped
                or editor._key != key or self._identity() != self.scope):
            return
        # A verified project's new editor accepts typing while the next state
        # loads. Resume it before a first keystroke can race the state reply.
        if (s.loading or not s.online) and (s.cid or not s.drafting_new or not s._binding
                                            or s._binding != s._identity(s.data)):
            return
        # Check another window's explicit save on entry, never on streaming
        # updates. Already resumed editors retain their original generation.
        if self._checked != visit and self._active(key):
            self._checked = visit
            self._reload()
        if self.snapshot is None or key not in self.snapshot.records or not self._active(key):
            return
        if editor.text() or editor.attachments.files():
            self._skipped.add(key)
            self.w.notify(tr("已有输入，未替换本机保留的原稿"))
            return
        record = self.snapshot.records[key]
        if not editor.restorable_drafts({key: record}):
            return
        try:
            editor.restore_drafts({key: record})
        except ValueError as error:
            self._skipped.add(key)
            self.w.notify(str(error))
        else:
            # Do not consume on read. Also prevents reinsertion after a local clear.
            self._remember(key)

    def _remember(self, key):
        # A later read can replace the workspace snapshot. Keep only the
        # single record and revision that this editor actually resumed.
        saved = self.snapshot
        self._restored[key] = storage.Snapshot(saved.scope, saved.version, {key: saved.records[key]},
                                               {key: saved.revisions[key]})

    def _schedule_warning(self):
        if self._scope() != self.scope:
            self._cleanup_key = None
        elif self._online() and not self.w.s.switching_editor:
            # Delivery may immediately open a newly created conversation.
            # Let navigation begin before deciding where to show the notice.
            QTimer.singleShot(0, self.w, self._warn_cleanup)

    def _warn_cleanup(self):
        key = self._cleanup_key
        if key is None:
            return
        if self._scope() != self.scope:
            self._cleanup_key = None
            return
        if (not self._online() or self.w.s.switching_editor
                or key in self.w.compose.pending_draft_keys()):
            return
        self._cleanup_key = None
        self.w.notify(tr("上一条消息已发送。本机草稿未能清理，请核对后再发送。"))

    def delivered(self, key):
        """Only a confirmed receipt can retire the resumed copy without an exit prompt."""
        original = self._restored.pop(key, None)
        if original is None:
            return
        self._skipped.add(key)
        try:
            # A confirmed write can arrive while authorization is being
            # refreshed. No editor may open, but the bound receipt still counts.
            if self._scope() != self.scope:
                raise ValueError
            # A peer can have acknowledged or cleared this same draft already.
            self.snapshot = storage.consume(self.scope, original, [key], missing_ok=True)
        except ValueError:
            self._cleanup_key = key
            self._schedule_warning()
        self.w.compose.drafts_changed.emit()

    def _pending(self):
        w = self.w
        return (getattr(w, "_branch_tasks", None) or getattr(w, "_project_request", None)
                or w.changes.busy() or w.compose.delivery.pending)

    def _retired(self, snapshot, key):
        # An intact, versioned file can establish absence. A lost file cannot.
        return (snapshot is not None and snapshot.scope == self.scope and bool(snapshot.version)
                and key in self._restored and key not in snapshot.records)

    def _edits(self, records, snapshot):
        changed = {}
        for key, record in records.items():
            saved = self._restored.get(key)
            original = saved.records[key] if saved else None
            if record == original:
                continue
            if self._retired(snapshot, key):
                # Cursor, mode or whitespace changes must never revive sent text.
                text, files = record["text"].strip(), record["files"]
                if not (text or files) or (text == original["text"].strip() and files == original["files"]):
                    continue
            changed[key] = record
        cleared = {key for key in self._restored.keys() - records.keys()
                   if not self._retired(snapshot, key) and self._active(key)}
        return changed, cleared

    def _original(self, snapshot, key):
        saved = self._restored.get(key)
        if saved is None:
            return key not in snapshot.records
        return (snapshot.revisions.get(key) == saved.revisions[key]
                and snapshot.records.get(key) == saved.records[key])

    def _for_storage(self, snapshot):
        if self._pending():
            raise ValueError(tr("仍有操作在等待回执。退出不会取消服务器已接收的任务。"))
        if self.scope is None or self._identity() != self.scope or snapshot is None:
            raise ValueError(tr("请先重新连接原工作区并确认本机草稿可用。"))
        records, cleared = self._edits(self.w.compose.draft_records(), snapshot)
        for key in records.keys() | cleared:
            if not self._active(key):
                raise ValueError(tr("原对话已不可用，未更改本机草稿。"))
            if not self._original(snapshot, key) and not self._retired(snapshot, key):
                raise ValueError(tr("本机原稿已变化，未覆盖其他窗口的更改。"))
        return records, cleared

    @staticmethod
    def _choose(box, name, keep_text, discard_text, enabled):
        box.setObjectName(name + "Exit")
        bind(box, 'windowTitle', "退出 Jarvis")
        box.setTextFormat(Qt.TextFormat.PlainText)
        keep = box.addButton(keep_text, QMessageBox.ButtonRole.AcceptRole)
        keep.setObjectName(name + "Keep")
        keep.setEnabled(enabled)
        discard = box.addButton(discard_text, QMessageBox.ButtonRole.DestructiveRole)
        discard.setObjectName(name + "Discard")
        cancel = box.addButton(tr("取消"), QMessageBox.ButtonRole.RejectRole)
        cancel.setObjectName(name + "Cancel")
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        box.deleteLater()
        if clicked is keep and keep.isEnabled():
            return "keep"
        if clicked is discard:
            return "discard"
        return "cancel"

    def _ask(self):
        box = QMessageBox(self.w)
        try:
            records, cleared = self._for_storage(self.snapshot)
        except ValueError as error:
            bind(box, 'text', "暂时无法保留聊天草稿")
            enabled = False
            box.setInformativeText(str(error) + tr("\n放弃并退出会丢失本次未保存的内容。"))
        else:
            enabled = True
            bind(box, 'text', "退出前要保留聊天草稿的更改吗？")
            where = tr("回到原对话时可继续输入")
            if self.w.compose.delivery._opening and (self.w.s.pid, "") in records:
                where = tr("续写将留在本项目的「新对话」中")
            info = tr("文字和附件仅保存在本机，不额外加密。{}，不会发送或共享。", where)
            if cleared:
                info += tr("\n其中 {} 份已清空，保存后将删除本机原稿。", len(cleared))
            box.setInformativeText(info)
        if self._restored:
            box.setInformativeText(box.informativeText() + tr("\n放弃更改不会改动本机已保存的内容。"))
        if self.w.workspace.review.git.changed_drafts():
            box.setInformativeText(box.informativeText() + tr("\nGit 提交说明将单独确认。"))
        if self.answers.changed_drafts():
            box.setInformativeText(box.informativeText() + tr("\n回答草稿将单独确认。"))
        return self._choose(box, "localDraft", tr("保存更改并退出") if self._restored else tr("保留在本机并退出"),
                            tr("放弃本次更改并退出") if self._restored else tr("放弃并退出"), enabled)

    def _ask_answers(self, changes):
        box = QMessageBox(self.w)
        issue = self.answers.save_issue()
        removed = sum(value is None for value in changes.values())
        existing = self.answers.snapshot and self.answers.snapshot.records.keys() & changes.keys()
        box.setText(tr("要保留 {} 份回答草稿的更改吗？", len(changes)))
        info = [tr("仅保存在本机，不额外加密。回到原问题时可继续填写，不会发送或共享。")]
        if issue:
            info.append(issue)
        elif removed:
            info.append(tr("其中 {} 份已清空，保存后将删除本机原稿。", removed))
        if existing:
            info.append(tr("放弃更改不会改动本机已保存的内容。"))
        box.setInformativeText("\n".join(info))
        return self._choose(box, "answerDraft", tr("保存更改并退出") if removed else tr("保留回答并退出"),
                            tr("放弃本次更改并退出") if existing else tr("放弃回答并退出"), not issue)

    def _ask_git(self, git, changes):
        box = QMessageBox(self.w)
        issue = git.save_issue()
        removed = sum(not text for text in changes.values())
        existing = git.snapshot and git.snapshot.records.keys() & changes.keys()
        box.setText(tr("要保存 {} 个项目的 Git 提交说明吗？", len(changes)))
        info = [issue] if issue else [tr("仅保留在本机，不额外加密。不会提交或发送。")]
        if removed and not issue:
            info.append(tr("其中 {} 份已清空，保存后将删除本机副本。", removed))
        if existing:
            info.append(tr("放弃更改不会改动本机已保存的内容。"))
        if git.uncertain:
            info.append(tr("再次提交前，请先核对提交历史。"))
        box.setInformativeText("\n".join(info))
        return self._choose(box, "gitDraft", tr("保存更改并退出") if removed else tr("保留提交说明并退出"),
                            tr("放弃本次更改并退出") if existing else tr("放弃提交说明并退出"), not issue)

    def _exit_state(self, git):
        reason = self.answers.blocking_reason() or git.blocking_reason()
        if reason:
            raise ValueError(reason)
        w = self.w
        try:
            edits = w.compose.draft_records()
        except ValueError as error:
            # Keep the existing explicit discard option for a blocked draft.
            edits = str(error), w.compose.input.document().revision()
        return (self.scope, self._identity(), w.s.navigation, self.snapshot, self.answers.revision,
                getattr(getattr(w.workspace, "files", None), "recovery_revision", 0),
                bool(self._pending()), edits, git.snapshot, git.changed_drafts(), frozenset(git.uncertain))

    def _settle_preedit(self):
        w = self.w
        editor = w.compose.input
        if not editor.composing:
            return
        if editor.hasFocus():
            raise ValueError(tr("请先完成选字，或按 Esc 取消后退出"))

        # Opening the first dialog would cancel preedit after taking the snapshot.
        # Reset it first, but leave any unexpected IME commit for the user to review.
        api, document = w.s.api, editor.document()

        def state():
            cursor = editor.textCursor()
            return (self.scope, self._identity(), w.s.navigation, w.s.pid, w.s.cid,
                    document.toRawText(), cursor.anchor(), cursor.position())

        before = state()
        if (not w.compose.cancel_preedit() or not isValid(editor) or editor.composing
                or w.compose.input is not editor or editor.document() is not document
                or w.s.api is not api or state() != before):
            raise ValueError(tr("请核对输入法选字和草稿内容后再退出"))
        raise ValueError(tr("已取消失去焦点的输入法选字，请核对内容后再退出"))

    def _save_chat(self):
        # A peer may have retired the original while the prompt was open.
        # Recheck before deciding whether to append, replace or skip each edit.
        latest = storage.load(self.scope)
        records, cleared = self._for_storage(latest)
        if not records and not cleared:
            self.snapshot = latest
            return False
        replace = (records.keys() & latest.records.keys()) | cleared
        self.snapshot = storage.save(self.scope, latest, records, replace=replace)
        for key in cleared:
            self._restored.pop(key, None)
        for key in records:
            self._remember(key)
        return True

    def can_close(self):
        if self.closing:
            return False
        self.closing = True
        try:
            blocker = self.answers.blocking_reason()
            if blocker:
                raise ValueError(blocker)
            self._settle_preedit()
            if self._restored and self._identity() == self.scope:
                self._reload()
            git = self.w.workspace.review.git
            if git.changed_drafts():
                git.sync_drafts()
            if self.answers.changed_drafts() and self.answers.online():
                try:
                    self.answers.reload()
                except ValueError:
                    # The answer prompt still offers discard or cancel.
                    pass
            api = self.w.s.api
            before = self._exit_state(git)

            def verify():
                # A nested dialog can outlive an edit, login or pending write.
                if self.w.s.api is not api or self._exit_state(git) != before:
                    raise ValueError(tr("草稿或工作区已变化，请核对后再退出"))

            try:
                chat_changes = any(self._edits(self.w.compose.draft_records(), self.snapshot))
            except ValueError:
                chat_changes = True
            chat = self._ask() if self._pending() or chat_changes else None
            if chat == "cancel":
                return False
            verify()
            if not self.w.workspace.can_close():
                return False
            verify()
            changes = git.changed_drafts()
            commit = self._ask_git(git, changes) if changes else None
            if commit == "cancel":
                return False
            if changes:
                verify()
            edits = self.answers.changed_drafts()
            answers = self._ask_answers(edits) if edits else None
            if answers == "cancel":
                return False
            if edits:
                verify()

            # All choices are final before the first write. Each successful
            # store advances its own baseline, even if another must be retried.
            saved, errors = [], []
            for choice, label, save in ((commit, tr("提交说明"), git.save_drafts),
                                        (answers, tr("回答草稿"), self.answers.save_drafts),
                                        (chat, tr("聊天草稿"), self._save_chat)):
                if choice == "keep":
                    try:
                        if save() is not False:
                            saved.append(label)
                    except ValueError as error:
                        errors.append(tr("{}未保存。{}", label, error))
            if errors:
                prefix = "、".join(saved) + tr("已保存。") if saved else ""
                raise ValueError(prefix + " ".join(errors))
            return True
        except ValueError as error:
            self.w.notify(str(error))
            return False
        finally:
            self.closing = False
