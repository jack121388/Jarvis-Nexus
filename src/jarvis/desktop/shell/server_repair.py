"""Two separate choices for checking and repairing the Ubuntu peer runtime."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import Qt

from ..design import motion_enabled
from ..i18n import labeled, tr
from ..services import server_repair as service, server_upgrade
from ..services.release import _version
from .actions import NewChatGuard
from .onboarding_deploy import _Consent
from .onboarding_network import label
from .server_upgrade import _CHANGED, _Job, _UpgradeDialog, _connection
from .setting_controls import SettingsButton


class _RepairJob(_Job):
    repair = True

    def _run(self, request):
        try:
            result = service.repair(request, progress=self._progress, cancelled=self._cancel.is_set)
        except Exception:
            result = None
        self.result.set_result(result)


class ServerRepairControl(SettingsButton):
    def __init__(self, page):
        super().__init__()
        self.updates = page.w.updates
        self.owner = self.updates.server_upgrade
        self.setObjectName("checkServerLibraries")
        self.note = page.row("服务器运行库", self).note
        self.note.show()
        NewChatGuard(self, lambda: _connection(self.updates, repair=True))
        self.clicked.connect(self._open)
        self.updates.changed.connect(self.refresh_ui)
        self.owner.changed.connect(self.refresh_ui)
        self.refresh_ui()

    def refresh_ui(self):
        peer = _connection(self.updates, repair=True)
        server = self.updates.server
        if self.owner.job:
            note = tr("正在检查服务器运行库…") if self.owner.job.repair else tr("正在升级服务器…")
        elif self.owner.after is not None:
            note = tr("正在核对服务器版本…")
        elif not server:
            note = tr("等待服务器连接")
        elif not server.version:
            note = server.label()
        elif _version(server.version) > _version(server_upgrade.BUNDLED_VERSION):
            note = tr("请先完成桌面端更新。")
        elif _version(server.version) < _version(server_upgrade.MIN_SERVER_VERSION):
            note = tr("请将服务器更新至 {} 或更高版本。", server_upgrade.MIN_SERVER_VERSION)
        elif not peer:
            note = tr("请通过 HTTPS 连接已配对的服务器。")
        elif self.updates.stage in ("downloading", "preparing"):
            note = tr("请先完成桌面端更新。")
        else:
            note = tr("检查 Ubuntu 服务器连接和传输所需的系统库。安装前会单独确认。")
        self.setText(tr("检查运行库…"))
        self.note.setText(note)
        self.setAccessibleDescription(note)
        self.setEnabled(bool(peer and self.owner.available()))

    def _open(self):
        peer = _connection(self.updates, repair=True)
        if not peer or not self.isVisible() or not self.isEnabled() or not self.owner.available():
            return
        parent = self.window()
        if not parent.findChild(_UpgradeDialog):
            _RepairDialog(parent, self.owner, peer).open()


class _RepairDialog(_UpgradeDialog):
    """Reuse account fields, host-key review, keyboard guards and job lifetime."""

    def __init__(self, parent, owner, peer):
        super().__init__(parent, owner, peer)
        self.setWindowTitle(tr("服务器运行库"))
        self.setObjectName("serverLibrariesDialog")
        self.consent.setText(tr("允许通过 SSH 检查运行库。本次检查不会安装软件。"))
        self.approve = _Consent(tr("同意使用免密 sudo 从 Ubuntu 系统软件源安装列出的运行库及必要依赖。"))
        self.approve.setObjectName("libraryInstallConsent")
        self.approve.setFocusPolicy(Qt.StrongFocus)
        self.approve.toggled.connect(self._enable)
        self.approve.hide()
        self.content.addWidget(self.approve)
        self.setTabOrder(self.address, self.approve)
        self._render()

    def _instructions(self):
        return labeled(label, "仅检查由 Jarvis 向导部署的 Ubuntu 用户服务。不会重新配对设备或重启 Jarvis。请确认服务器没有待执行的电源或唤醒计划。", muted=True)

    def _valid(self):
        return self.peer == _connection(self.owner.updates, repair=True) and self.owner.available()

    def _enable(self):
        if self.mode == "proposal":
            self.primary.setEnabled(self.approve.isChecked() and self._valid())
        else:
            super()._enable()

    def _sync(self):
        if self.mode == "proposal" and not self._valid():
            self._result("stale", tr(_CHANGED))
        else:
            super()._sync()

    def _clear(self):
        super()._clear()
        self.approve.setChecked(False)

    def _forward(self):
        if self.mode == "result":
            return super()._forward()
        if not self.isVisible() or not self.primary.isVisible() or not self.primary.isEnabled():
            return
        if not self._valid():
            self._result("stale", tr(_CHANGED))
            return
        if self.mode == "form":
            target = self._target()
            if not target or not self.consent.isChecked():
                return
            request = service.RepairRequest(
                base=self.peer.base, current=self.peer.current, target=target, key_file=self.key_file.text(),
                authorized=True, scope=self.peer.scope)
        elif self.mode == "trust" and self.request and self.trust.isChecked():
            request = self.request
        elif self.mode == "proposal" and self.request and self.request.plan and self.approve.isChecked():
            request = replace(self.request, install=True)
        else:
            return
        self.mode = "busy"
        self._clear()
        self.request = None if request.install else request
        if not self.owner.start(self, self.peer, request, worker=_RepairJob):
            self._result("error", tr("无法开始运行库检查，请稍后再试。"))
        else:
            self._render()

    def _progress(self):
        message, cancellable, stopping = self.owner.progress
        status = tr("正在取消检查…") if stopping else message or tr("正在核对服务器身份…")
        self.message.setText(status)
        self.progress.setAccessibleName(status)
        self.progress.setVisible(motion_enabled())
        self.hint.setText(tr("已确认安装，请等待系统包管理器完成操作。"))
        self.hint.setVisible(not cancellable and not stopping)
        self.back.setEnabled(cancellable and not stopping)

    def _complete(self, result):
        if self.mode != "busy":
            return
        if result.state == "trust":
            return super()._complete(result)
        if result.state == "missing":
            if not self._valid() or not self.request or not result.plan:
                self._result("stale", tr(_CHANGED))
                return
            self.request = replace(self.request, plan=result.plan, trusted=result.plan.fingerprint)
            self.mode = "proposal"
            self.address.setPlainText(self.peer.base + "\nSSH · " + self.request.target)
            names = "\n".join(result.plan.packages)
            self.message.setText(tr("缺少以下运行库\n{}\n\n确认后将联网刷新 apt 索引并安装缺项。不会更改设备登记或重启 Jarvis。", names))
            self._render()
            # A short display can put consent below the fold. Start on the
            # server address and require an explicit move to the checkbox.
            self.address.setFocus()
            return
        self._result("ready" if result.state == "healthy" else result.state, result.message)

    def _render(self):
        if hasattr(self, "approve"):
            self.approve.setVisible(self.mode == "proposal")
        if self.mode == "proposal":
            self.form.hide()
            self.details.hide()
            self.progress.hide()
            self.hint.hide()
            self.message.show()
            self._message_tone()
            self.title.setText(tr("确认安装运行库"))
            self.primary.setText(tr("安装缺少的运行库"))
            self.primary.show()
            self.back.setText(tr("取消"))
            self.back.setEnabled(True)
            self._enable()
            self.area.verticalScrollBar().setValue(0)
            self.fit()
            return
        super()._render()
        if self.mode != "trust":
            self.title.setText(tr("服务器运行库"))
        if self.mode in ("form", "trust"):
            self.primary.setText(tr("确认并检查") if self.mode == "trust" else tr("开始检查"))
        self.fit()

    def refresh_theme(self):
        super().refresh_theme()
        if hasattr(self, "approve"):
            self.approve.refresh_theme()
