"""Keep each submission attached to the editor that produced it."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from time import monotonic
from uuid import uuid4

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox

from ..i18n import bind, tr
from ..services.changes import supports_scene


def supports_fast(session, model_id):
    """Fast mode requires an explicit model and a current capability from the server."""
    profile = session.profile
    if not model_id or getattr(session, "profile_unavailable", False) or profile.get("modelsUnavailable"):
        return False
    models = profile.get("models")
    if not isinstance(models, list):
        return False
    model = next((m for m in models if isinstance(m, dict) and m.get("id") == model_id), {})
    return model.get("fast") is True


@dataclass
class _Pending:
    body: dict
    origin: tuple
    phase: str = "sending"
    accepted: str = ""
    reading_mark: tuple[int, str] | None = None
    preview: tuple[str, str] | None = field(default=None, repr=False)
    other: dict | None = field(default=None, repr=False)
    paste_issue: str = ""
    flipped: bool = False
    notice: object | None = field(default=None, repr=False, compare=False)
    receipt_scope: tuple | None = field(default=None, repr=False, compare=False)
    last_check: float = field(default=0.0, compare=False)

    @property
    def key(self):
        return self.body["project"], self.body["chat"]

    @property
    def slot(self):
        return *self.key, self.body["requestId"]


class Delivery:
    """An explicit retry reuses the complete original request, including its ID."""

    def __init__(self, composer):
        self.editor = composer
        self.window = composer.w
        self.session = self.window.s
        self._outbox = {}
        self._scope = None
        self._opening = self._updating = None
        self._update_notice = None
        self._navigation = 0
        self._timer = QTimer(composer)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._resume)
        self._background = QTimer(composer)
        self._background.timeout.connect(self._poll_background)
        self._background_read = None

    def _current(self):
        return self._outbox.get((self.session.pid, self.session.cid))

    def _waiting_notice(self, item, text):
        if item is None:
            self.window.notify(text)
            return
        self._dismiss_wait(item)
        item.notice = self.window.notify(text)

    def _dismiss_wait(self, item):
        # The banner may already belong to a different request or user action.
        if item.notice is not None:
            self.window.dismiss_notice(item.notice)
            item.notice = None

    def _dismiss_update(self):
        if self._update_notice is not None:
            self.window.dismiss_notice(self._update_notice)
            self._update_notice = None

    def explain_wait(self):
        item = self._current()
        if self._opening or self._updating:
            self._dismiss_update()
            self._update_notice = self.window.notify(tr("上一条已收到，当前输入未发送，请等对话更新后再发"))
        elif item and item.accepted:
            self._waiting_notice(item, tr("上一条已收到，当前输入未发送，请等对话更新后再发"))
        elif item and item.phase in ("recover", "restoring"):
            self._waiting_notice(item, tr("当前输入未发送，请先核对原消息和续写"))
        elif item and not item.accepted:
            self._waiting_notice(item, tr("上一条还在确认，当前输入未发送，请稍后再发"))

    def rebind(self):
        # Pending request IDs and callbacks belong to the previous session.
        self._timer.stop()
        self._background.stop()
        self._background_read = None
        self._dismiss_update()
        for item in self._outbox.values():
            self._dismiss_wait(item)
        self._outbox.clear()
        self._opening = self._updating = None
        self._scope = None
        self._navigation += 1

    def forget_projects(self, projects):
        # Late responses check the original outbox entry before restoring text.
        for key in tuple(self._outbox):
            if key[0] in projects:
                self._dismiss_wait(self._outbox.pop(key))

    def _origin(self):
        return self._navigation, self.session.navigation

    def _editing(self):
        return (self.editor.input.composing or self.editor._choosing_files is not None
                or self.editor._restoring)

    def _ready(self):
        return (self.session.online and not self.session.loading and not self.session.switching_editor
                and not self.session.chat().get("archived"))

    @property
    def account_issue(self):
        """Require one confirmed login before sending, including after a degraded startup."""
        s = self.session
        account = s.profile.get("account")
        logged_in = account.get("loggedIn") if isinstance(account, dict) else None
        # A failed background refresh preserves the last confirmed profile.
        if not s.online or logged_in is True:
            return ""
        if getattr(s, "profile_unavailable", False):
            return tr("暂时无法确认登录状态，请稍后重试")
        if logged_in is False:
            return tr("请先在设置中登录 Codex")
        return tr("正在检查 Codex 登录状态…")

    def opening(self, key):
        """Keep the same editable document across this one confirmed navigation."""
        if self._opening is None:
            return False
        source, target, navigation, _ = self._opening
        s = self.session
        if (self.editor._key == source and navigation == s.navigation
                and not s.authorization_lost):
            if key == source and s.switching_editor:
                return True
            if key == target and self._ready() and s.opened_chat_navigation == navigation:
                self.editor.attach_chat(target)
        self._opening = None
        return False

    def _first_prompt(self):
        """Preview only the initiating editor, through its own receipt navigation."""
        s = self.session
        if (s.cid or not s.online or s.authorization_lost or s.missing_project
                or self.editor._key != (s.pid, "") or not s._binding or s._binding != s._identity(s.data)):
            return
        if self._opening:
            source, (_, cid), navigation, preview = self._opening
            if source != self.editor._key or navigation != s.navigation or not s.switching_editor:
                return
        else:
            item = self._current()
            if (not item or item.origin != self._origin() or item.phase not in ("sending", "accepted")
                    or s.switching_editor or s.loading):
                return
            cid, preview = item.accepted, item.preview
        if cid and any(c["id"] == cid and (c["archived"] or c["project"] != s.pid)
                       for c in s.data["chats"]):
            return
        return preview

    @property
    def pending(self):
        return any(not item.accepted and item.phase != "recover" for item in self._outbox.values())

    @property
    def busy(self):
        item = self._current()
        return bool(self._opening or self._updating or (item and item.phase != "unknown"))

    @property
    def uncertain(self):
        item = self._current()
        return bool(item and item.phase == "unknown")

    @property
    def recovering(self):
        item = self._current()
        return bool(item and item.phase == "recover")

    @property
    def status(self):
        if self._opening or self._updating:
            return tr("已发送，正在更新对话") if self.session.online else tr("已发送，正在重新连接")
        item = self._current()
        if not item:
            return ""
        if item.phase == "recover":
            return tr("当前为原消息") if item.flipped else tr("当前为续写")
        return {"sending": tr("正在发送…"), "checking": tr("正在核对回执…"), "restoring": tr("正在取回原消息…"),
                "accepted": tr("服务器已收到消息"), "unknown": tr("发送结果待确认")}[item.phase]

    def refresh(self):
        """Called after the composer has restored the selected conversation."""
        # An earlier retry must not post after Stop, even if the task resumes.
        # A confirmed receipt still settles before the navigation check.
        chat = self.session.chat()
        if self._updating:
            key, after = self._updating
            if key != (self.session.pid, self.session.cid) or self.session.state_applied > after:
                self._updating = None
        if not self._opening and not self._updating:
            self._dismiss_update()
        unavailable = self.session.loading or chat.get("archived") or chat.get("stopping")
        scope = None if unavailable else (self.session.pid, self.session.cid)
        if self._scope != scope:
            self._navigation += 1
            self._scope = scope
        item = self._current()
        if item and (item.phase == "restoring" or item.accepted):
            # Streaming refreshes can otherwise keep postponing a rejected draft
            # after the IME or attachment picker has already released the editor.
            self._timer.start(100 if self._editing() else 0)
        elif not self._ready() or not item or item.phase != "unknown":
            self._timer.stop()
        elif not self._timer.isActive():
            self._timer.start(3000)
        if not self._background.isActive() and any(
                other is not item and other.phase == "unknown" for other in self._outbox.values()):
            self._background.start(5000)
        show = getattr(getattr(self.window, "conversation", None), "preview_first", None)
        if show:
            show(self._first_prompt())
        office = getattr(self.window, "office", None)
        if office:
            sending = (item and item.phase in ("sending", "checking", "accepted")
                       and item.body["mode"] in ("send", "implement"))
            office.set_receiving(bool(self._opening or self._updating or sending))

    def _resume(self):
        item = self._current()
        if item and item.phase == "restoring":
            self._recover(item)
        elif item and item.accepted:
            self._finish(item)
        elif item and item.phase == "unknown" and self._ready():
            self._query("auto")

    def _receipt_scope(self, *, background=False):
        s = self.session
        # Sending can use the last confirmed profile. For an unattended
        # lookup, wait for the reconnect and any navigation to finish.
        if background and (s.loading or s.switching_editor or s.profile_unavailable):
            return None
        account = s.profile.get("account")
        if (s is self.window.s and not self.window._closed and not self.window._locked
                and s.online and not s._closed and not s.api._closed and not s.authorization_lost
                and s._binding and s._binding == s._identity(s.data)
                and isinstance(account, dict) and account.get("loggedIn") is True):
            return s.api, s._binding, dict(account)

    def _poll_background(self):
        # One lookup per tick across the window. A missing receipt must not
        # starve a later submission or borrow the active chat's controls.
        if self._background_read is not None:
            return
        scope = self._receipt_scope(background=True)
        current = self._current()
        item = min((other for other in self._outbox.values()
                    if other is not current and other.phase == "unknown" and other.receipt_scope == scope),
                   key=lambda other: other.last_check, default=None)
        if not scope or not item:
            self._background.stop()
            return
        self._query("auto", background=item)

    def _build(self, mode, proposal, original=None):
        s = self.session
        project, chat = s.project(), s.chat()
        if chat.get("archived"):
            raise ValueError(tr("请先恢复已归档的对话"))
        if not self._ready():
            raise ValueError(tr("正在连接或切换对话，请稍后再发送"))
        if not s.pid or project.get("id") != s.pid:
            raise ValueError(tr("请先选择项目"))
        if s.cid and (chat.get("id") != s.cid or chat.get("project") != s.pid):
            raise ValueError(tr("对话已变更，请重新选择"))
        if chat.get("stopping") or chat.get("saving") or (chat.get("compact") or {}).get("state") == "running":
            raise ValueError(tr("请等当前操作完成后再发送"))
        if issue := self.account_issue:
            raise ValueError(issue)
        running = chat.get("status") == "running"
        if mode is None:
            mode = "queue" if running else "send"
        # Older servers must reject execution instead of treating the confirming PC as the plan's origin.
        if proposal is not None and mode in ("send", "implement") and not running:
            mode = "implement"
        elif mode not in ("send", "queue", "steer") or running != (mode != "send"):
            raise ValueError(tr("任务状态已变更，请核对发送方式"))
        if s.data.get("question") and running:
            mode = "queue"

        # The live editor owns the next message, including its preferences.
        # Re-evaluate server state but never borrow that editor's settings.
        draft = original if original is not None else deepcopy(self.editor.payload())
        latest = chat.get("latestTurn") or ""
        body = dict(project=s.pid, chat=s.cid, mode=mode,
                    model=draft.get("model", ""), effort=draft.get("effort", ""),
                    target=draft.get("target", "auto"))
        # Steering adds input to the current turn without changing its service tier.
        if mode != "steer" and draft.get("fast") is True:
            if not supports_fast(s, body["model"]):
                raise ValueError(tr("当前模型暂时无法加速，请关闭加速或切换模型后重试"))
            body["fast"] = True
        if s.cid:
            body["expectedTurn"] = latest
        elif original is not None:
            # Receipt matching includes the original preview, even after a server upgrade.
            if "scene" in original:
                body["scene"] = original["scene"]
        elif supports_scene(s.data):
            body["scene"] = s.current_scene()
        if proposal is not None:
            turn_id = proposal.get("id") if isinstance(proposal, dict) else proposal
            turn = (s.data.get("turns") or [{}])[-1]
            if (running or not latest or latest != turn_id or latest != turn.get("id")
                    or turn.get("state") != "done" or not turn.get("proposed")):
                raise ValueError(tr("计划已更新或正在执行，请核对最新回复"))
            body.update(proposalTurn=latest, target=turn.get("target") or "auto",
                        collaboration="default", files=[],
                        text="请按照刚才确认的计划开始实施，并验证结果。")
            return body

        body.update(text=draft["text"], files=draft.get("files", []),
                    collaboration=draft.get("collaboration", "default"))
        if not body["text"].strip() and not body["files"]:
            raise ValueError(tr("请输入消息或添加文件"))
        return body

    def send(self, mode=None, proposal=None):
        self.refresh()
        if self._opening or self._updating:
            return False
        item = self._current()
        if item:
            if item.phase == "recover":
                self.window.notify(tr("请先核对原消息和续写，选择要保留的输入"))
            elif not item.accepted:
                self._waiting_notice(item, tr("上一条消息还在确认中，请先核对回执"))
            return False
        try:
            body = self._build(mode, proposal)
        except ValueError as exc:
            self.window.notify(str(exc))
            return False
        body["requestId"] = uuid4().hex
        item = _Pending(body, self._origin(), receipt_scope=self._receipt_scope())
        if proposal is None and (self._editing() or self.editor._key != item.key):
            return False
        view = getattr(self.window, "conversation", None)
        if view is not None and body["chat"] and body["mode"] == "send" and proposal is None:
            item.reading_mark = view.reading_mark()
        self._outbox[item.key] = item
        if proposal is None:
            if not body["chat"]:
                text = " ".join(body["text"].split())
                files = body["files"]
                name = files[0]["name"] if files else ""
                if len(files) > 1:
                    name += tr(" 等 {} 个附件", len(files))
                item.preview = (text if len(text) <= 120 else text[:119] + "…"), name
            self.editor.detach_submission(item)
        self._post(item)
        return True

    def _post(self, item, retry=False):
        item.phase = "sending"
        self.editor.refresh()

        def failed(error):
            if self._outbox.get(item.key) is not item:
                return
            item.preview = None
            status = getattr(error, "status", 0)
            rejection = ""
            if status == 400 and "proposalTurn" in item.body:
                rejection = str(error)
                if rejection == tr("请求内容有误"):
                    rejection += tr("。请确认 Jarvis 服务器已升级，旧版不支持按原计划实施。")
            # A retry that fails locally says nothing about the original POST.
            if not retry and (not getattr(error, "sent", True)
                              or (400 <= status < 500 and status not in (403, 408, 499))):
                self._recover(item)
                self.window.notify(rejection or str(error))
                self.session.refresh()
                return
            item.phase = "unknown"
            self.editor.refresh()
            if self._current() is item:
                notice = tr("发送结果待确认，将自动核对回执，不会自动重发")
                if rejection:
                    notice = tr("本次重试被拒绝，原请求仍在核对回执。{}", rejection)
                self._waiting_notice(item, notice)
                self._query("auto")

        def done(result):
            cid = result.get("id") if isinstance(result, dict) else None
            if self._valid_receipt(item, cid):
                self._accept(item, cid)
            else:
                failed(tr("服务器未返回有效回执"))

        self.session.api.post("send", item.body, done, failed)

    @staticmethod
    def _valid_receipt(item, cid):
        return (isinstance(cid, str) and len(cid) == 32
                and all(c in "0123456789abcdef" for c in cid)
                and (not item.body["chat"] or item.body["chat"] == cid))

    def check(self):
        return self._query("check")

    def retry(self):
        return self._query("retry")

    def discard(self):
        return self._query("discard")

    def _query(self, action, *, background=None):
        item = background if background is not None else self._current()
        if background is not None:
            if action != "auto":
                return False
            self._background_read = item
            epoch = self.session.connection_epoch
        elif (not item or item.phase != "unknown" or not self._ready()
              or action in ("discard", "retry") and self._editing()):
            if action != "auto" and not (item and item.accepted):
                self._waiting_notice(item, tr("暂时无法核对回执，请稍后重试"))
            return False
        click = self._draft_state() if action in ("discard", "retry") else None
        item.phase = "checking"
        item.last_check = monotonic()
        origin = self._origin()
        if background is None:
            self.editor.refresh()

        def waiting(reason=""):
            item.phase = "unknown"
            if background is None or self._current() is item:
                self.editor.refresh()
            if action != "auto" and self._current() is item:
                self._waiting_notice(item, str(reason) or tr("暂未找到回执，可以按原内容重试"))

        def received(result=None, error=None):
            if self._background_read is item:
                self._background_read = None
            if self._outbox.get(item.key) is not item:
                return
            if error is not None:
                return waiting(error)
            if background is not None and (epoch != self.session.connection_epoch
                                           or item.receipt_scope != self._receipt_scope(background=True)):
                return waiting()
            cid = result.get("id") if isinstance(result, dict) else None
            if self._valid_receipt(item, cid):
                if background is not None:
                    # A return to the same editor while the GET was in flight
                    # cannot turn a background receipt into a navigation.
                    item.origin = ()
                self._accept(item, cid)
                return
            if action == "auto":
                return waiting()
            if (cid != "" or not self._ready() or self._current() is not item
                    or origin != self._origin() or click and (self._editing() or click != self._draft_state())):
                waiting(tr("请重新核对发送结果"))
                return
            if action == "discard":
                self._recover(item)
                self.window.notify(tr("已停止核对，放弃重试不会取消已执行的任务"))
            elif action == "retry":
                try:
                    current = self._build(item.body["mode"], item.body.get("proposalTurn"), item.body)
                except ValueError as exc:
                    waiting(exc)
                    return
                if dict(current, requestId=item.body["requestId"]) != item.body:
                    waiting(tr("对话或项目状态已变更，未重试上一条消息"))
                    return
                item.origin = origin
                self._post(item, retry=True)
            else:
                waiting()

        self.session.api.get("receipt", {"id": item.body["requestId"]}, received,
                             lambda error: received(error=error))
        return True

    def _draft_state(self):
        doc = self.editor.input.document()
        return (self._origin(), self.session.api, self.session.connection_epoch, doc,
                doc.revision(), self.editor.payload(), self.editor._paste_issue)

    def _recover(self, item):
        """A definite rejection or an explicit decision to stop checking."""
        self._dismiss_wait(item)
        item.phase = "restoring"
        if item.other is None:  # A plan confirmation never detached the editor.
            del self._outbox[item.key]
        elif item.key != self.editor._key:
            self.editor.settle_stored(item.key)
        elif not self._editing():
            item.phase = "recover"
            if not self.editor.has_continuation(item) and self.editor.swap_submission(item):
                self._release(item)
        self.editor.refresh()

    def _release(self, item):
        self._dismiss_wait(item)
        self.editor._editors.forget(item.slot)
        del self._outbox[item.key]
        self.editor._draft_update.start()

    def _can_resolve(self, item):
        return (item and self._current() is item and item.phase == "recover"
                and self.editor._key == item.key and not self._editing()
                and not self.session.loading and not self.session.switching_editor
                and not self.window._closed and not self.window._locked and not self.session._closed
                and not self.window.local_drafts.closing
                and not getattr(self.session, "authorization_lost", False))

    def swap(self):
        item = self._current()
        if self._can_resolve(item) and self.editor.swap_submission(item):
            self.editor.refresh()
            self.editor.focus_input()

    def keep(self):
        item = self._current()
        if not self._can_resolve(item):
            return
        other = item.other
        if (other["text"] or other["files"] or self.editor._editors.has_history(item.slot)
                or other["options"] != self.editor.options()):
            before = self._draft_state()
            label = tr("续写") if item.flipped else tr("原消息")
            files = len(other["files"])
            suffix = tr("及其 {} 个附件", files) if files else ""
            box = QMessageBox(self.window)
            bind(box, 'windowTitle', "保留当前输入")
            box.setText(tr("仅保留当前输入，放弃{}{}？", label, suffix))
            box.setInformativeText(tr("可以先取消，切换查看或复制。"))
            discard = box.addButton(tr("放弃") + label, QMessageBox.ButtonRole.DestructiveRole)
            cancel = box.addButton(tr("取消"), QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(cancel)
            box.setEscapeButton(cancel)
            box.exec()
            confirmed = box.clickedButton() is discard
            box.deleteLater()
            if (not confirmed or not self._can_resolve(item)
                    or other is not item.other or before != self._draft_state()):
                return
        self._release(item)
        self.editor.refresh()
        self.editor.focus_input()

    def _accept(self, item, cid):
        if self._outbox.get(item.key) is not item:
            return
        item.phase, item.accepted = "accepted", cid
        self._dismiss_wait(item)
        self.editor._editors.forget(item.slot)
        item.other = None
        local = getattr(self.window, "local_drafts", None)
        if local and "proposalTurn" not in item.body:
            local.delivered(item.key)
        if self._current() is item and self.editor._key == item.key:
            if self._ready() and item.origin == self._origin() and item.reading_mark is not None:
                self.window.conversation.follow_sent(item.reading_mark)
            self._finish(item)
        else:
            # If navigation is still pending, the editor will settle on switch.
            item.origin = ()
            self.editor.settle_stored(item.key)
            self.session.refresh()

    def _finish(self, item):
        # Preedit text and an open file picker can both hide a draft in progress.
        if self._editing():
            self._timer.start(100)
            return
        self._dismiss_wait(item)
        del self._outbox[item.key]
        body = item.body
        follow = (item.accepted != self.session.cid and item.origin == self._origin()
                  and not self.session.authorization_lost)
        if "proposalTurn" in body:
            draft = self.editor.payload()
            if not draft["text"].strip() and not draft.get("files"):
                self.editor.set_mode("default")
        if follow:
            self._opening = item.key, (body["project"], item.accepted), self.session.navigation + 1, item.preview
        elif (body["mode"] in ("send", "implement") and body["chat"] and not self.session.chat().get("archived")
              and (self.session.chat().get("latestTurn") or "") == body["expectedTurn"]):
            # The next Enter needs the new turn ID and the real queue state.
            self._updating = item.key, self.session.state_started
        # A delayed acknowledgement may settle a prior new-chat draft. It
        # must not hijack a later visit to the project's empty composer.
        if follow:
            from ..office import ambience
            ambience.attach(self.window, item.accepted)
            office = getattr(self.window, "office", None)
            if office and not body["chat"]:
                office.expect_chat(item.accepted)
            self.session.select(item.accepted, body["project"])
        else:
            self.editor.refresh()
            self.session.refresh()
