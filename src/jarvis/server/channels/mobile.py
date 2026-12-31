"""Owner-only attachment inbox and explicit actions, separate from AI instructions."""

import base64
from collections import OrderedDict
import hashlib
import json
import re
import sqlite3
import time
from typing import NamedTuple

from . import _mobile_relay as relay, media, mobile_files
from .media import MAX_AI, MAX_MEDIA, require
from .phone_questions import PhoneError
from ...resources.protocol import ResourceError
from ..projects import workspace


COMMAND = 3
HELP = ("先发图片或文件，再选操作。附件最多暂存 30 分钟，最多 8 个，每个不超过 20 MiB。\n"
        "/文件 查看附件和编号\n"
        "/保存 W 保存到 Windows 下载目录，也可写 /保存 #2 M 桌面 或指定绝对目录\n"
        "/取回 M /Users/me/Downloads/报告.pdf 取回电脑文件\n"
        "/分析 总结附件 交给 AI，多个附件可写 /分析 #1,#2 对比内容 或 /分析 全部 总结（合计 16 MiB）\n"
        "/交付 列出最近一次手机任务的文件，再发 /交付 #1 或 /交付 相对路径\n"
        "/重试 #2 重新下载附件\n/清空附件 清除暂存\n"
        "W 为 Windows，M 为 Mac，S 为服务器。没有明确指令时，附件不会交给 AI 或发送到电脑。")
_DOWNLOAD_HELP = ("\n超限文件可发 /临时下载 M 文件绝对路径 或 /临时下载 交付 #编号。"
                  "上限 128 MiB，5 分钟内取件一次。发 /撤销下载 取消。")
_ACTIONS = {"/文件": "list", "/保存": "save", "/取回": "fetch", "/分析": "analysis",
            "/交付": "result", "/重试": "retry", "/清空附件": "clear",
            "/临时下载": "download", "/撤销下载": "revoke"}
_ERRORS = {
    "usage": "请核对命令、文件编号和路径。发送 /文件 查看用法。",
    "invalid_name": "文件名不安全或不适用于目标设备，请改名后重发。",
    "invalid": "附件或路径格式无效。请重新发送，或用 /文件 查看用法。",
    "provider": "平台未能处理附件。请检查机器人权限或稍后重发。",
    "provider_timeout": "附件下载中断，未收到完整文件。请检查网络后重试。",
    "provider_denied": "平台拒绝访问附件。请检查机器人下载、上传和单聊权限，再重新发送。",
    "media_crypto": "当前服务器的 OpenSSL 无法处理微信附件，请在桌面端传输。",
    "invalid_image": "无法识别这张图片，请改用原始文件发送。",
    "too_large": "附件超过 20 MiB 的手机传输上限。请用桌面端传输。",
    "download_disabled": "未能确认安全的临时下载服务，未生成链接。请用桌面端传输。",
    "download_size": "临时下载仅适用于超过 20 MiB 且不超过 128 MiB 的文件。其他文件请用普通取件或桌面端传输。",
    "download_busy": "已有文件正在下载。请完成后再申请，或先发送 /撤销下载。",
    "ai_limit": "提交给 AI 的附件合计不能超过 16 MiB。请分批选择或减小文件后重试。",
    "full": "暂存区已有 8 个附件。请先处理，发送 /清空附件 后再上传。",
    "missing": "没有找到指定附件，可能已过期或被清空。请重新上传。",
    "choose": "有多个附件。请用 /文件 查看编号，再发送 /保存 #编号 W 或 /分析 #编号 要求。",
    "folder": "目标目录不可用。请在设备上创建目录，再发送 /保存 并指定绝对目录。",
    "exists": "目标目录已有同名文件，未覆盖。请换一个目录，或改名后重试。",
    "not_found": "没有找到文件或目录，请核对路径后重试。",
    "offline": "设备离线或尚未配对，请在桌面端连接后重发命令。",
    "denied": "无权访问该文件或设备。请检查设备授权，并避开凭证、隐藏路径和链接。",
    "changed": "文件、目录或设备绑定已变化。请核对后重发命令。",
    "checksum": "文件校验失败，未确认传输成功。请重新选择原文件。",
    "unsupported": "该设备暂不支持文件传输，请升级 Jarvis 后重试。",
    "no_result": "当前对话没有对应的已完成任务或文件。请确认文件出现在最近一次手机任务的回复中。",
    "unverified_result": "这轮任务没有匹配的已核验文件。请在桌面端查看交付记录。",
    "installer": mobile_files.INSTALLER,
    "select_result": "请先发送 /交付 并核对这轮任务的文件编号。",
    "artifact": "交付文件不可访问、已变化或过大。请在桌面端核对文件和大小。",
    "uncertain": "无法确认文件是否已提交，未自动重试。请先核对手机或目标目录，再决定是否重发命令。",
    "save_uncertain": "保存结果无法确认。请先核对目标目录，确认没有同名文件后再发送保存命令。",
    "download_interrupted": "上次临时下载申请已中断。请重新发送 /临时下载 命令获取新链接。",
    "cancelled": "文件操作已取消。",
    "io": "文件操作未完成，请检查设备连接和存储空间。核对目标后可重发命令。",
}
_TTL = 30 * 60
_CAPACITY = 8


def error(code):
    return _ERRORS.get(code, _ERRORS["io"])


def command(text):
    first = text.split(None, 1)
    return _ACTIONS.get(first[0]) if first else None


def prepare(db):
    db.execute("""CREATE TABLE IF NOT EXISTS mobile_inbox(
        n INTEGER PRIMARY KEY AUTOINCREMENT, rid TEXT NOT NULL UNIQUE, expires INTEGER NOT NULL,
        source TEXT NOT NULL, name TEXT, size INTEGER, sha TEXT)""")


def retire_legacy_deliveries(db):
    """Seal unclaimed, unverified requests before either version can work the queue."""
    rows = db.execute("SELECT rid,file_task FROM pending WHERE command=? AND chat IS NULL "
                      "AND NOT file_claim AND file_task IS NOT NULL", (COMMAND,)).fetchall()
    blocked = json.dumps(dict(action="error", code="select_result"))
    for rid, encoded in rows:
        try:
            task = json.loads(encoded)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(task, dict):
            continue
        action = task.get("action")
        if action != "result" and not (action == "download" and "turn" in task):
            continue  # Explicit computer downloads are independent of AI receipts.
        digest, path = task.get("manifest"), task.get("path")
        if (isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)
                and isinstance(path, str) and re.fullmatch("receipt:(?:list|[0-9a-f]{32})", path)):
            continue
        # Preserve rid, seen and the reply window. Claimed rows keep their
        # original action so both versions report uncertain/interrupted.
        db.execute("UPDATE pending SET file_task=?,receipt_pending=0 WHERE rid=?", (blocked, rid))


def cutoff(db):
    return db.execute("SELECT coalesce(max(n),0) FROM mobile_inbox").fetchone()[0]


def _select(db, args, action, now):
    parts = args.split(None, 1)
    ids = [r[0] for r in db.execute("SELECT n FROM mobile_inbox WHERE expires>? ORDER BY n", (now,))]
    require(ids, "missing")
    if parts and parts[0].startswith("#"):
        require(re.fullmatch(r"#[0-9]{1,18}(?:[,，]#?[0-9]{1,18}){0,7}", parts[0]), "usage")
        numbers = [int(n.lstrip("#")) for n in re.split("[,，]", parts[0])]
        require(len(numbers) == len(set(numbers)) and set(numbers) <= set(ids), "missing")
        args = parts[1] if len(parts) > 1 else ""
    elif parts and parts[0] == "全部" and action == "analysis":
        numbers = ids
        args = parts[1] if len(parts) > 1 else ""
    else:
        require(len(ids) == 1, "choose")
        numbers = ids
    require(len(numbers) == 1 or action == "analysis", "usage")
    return numbers, args


class _Offer(NamedTuple):
    manifest: str
    pending: str
    expires: float = 0


class Inbox:
    """Descriptor rows live in the protected channel DB. Plaintext cache is RAM only."""

    def __init__(self, gateway):
        self.g = gateway
        self.cache = OrderedDict()
        self.offer = None
        # A retained inbox can predate a rejected upload or a chat switch.
        # Until a fresh upload arrives, select older items explicitly.
        self.need_number = True
        self.latest = None
        self.next_purge = 0

    def plan(self, rid, text, source, recipient, now, expires):
        # Called only after deduplication and authentication, in the same
        # transaction as the durable queue. Freeze indices and device identity.
        g, db = self.g, self.g.db
        try:
            if source is not None:
                # After rejecting a newer attachment, a bare /保存 must not
                # silently use a different (older) file that is still present.
                self.need_number = True
                require(g.media is not None, "unsupported")
                require(not source.get("error"), source.get("error", "invalid"))
                db.execute("DELETE FROM mobile_inbox WHERE expires<=?", (now,))
                require(db.execute("SELECT count(*) FROM mobile_inbox").fetchone()[0] < _CAPACITY, "full")
                until = min(now + _TTL, expires // 1000)
                row = db.execute("INSERT INTO mobile_inbox(rid,expires,source) VALUES(?,?,?)",
                                 (rid, until, json.dumps(source)))
                self.need_number = False
                self.latest = row.lastrowid
                return dict(action="receive", ids=[row.lastrowid])
            action = command(text)
            if not action:
                return None
            parts = text.split(None, 1)
            args = parts[1] if len(parts) > 1 else ""
            task = dict(action=action)
            if action in ("download", "revoke"):
                require(getattr(g.store, "mobile_downloads", None), "download_disabled")
                if action == "revoke":
                    require(not args, "usage")
                    return task
                words = args.split(None, 1)
                require(len(words) == 2, "usage")
                action = "result" if words[0] == "交付" else "fetch"
                if action == "result":
                    args = words[1]
            if action in ("list", "clear"):
                require(not args, "usage")
                task["cutoff"] = cutoff(db)
                return task
            require(g.media is not None, "unsupported")
            if action in ("analysis", "retry", "save"):
                if self.need_number and not args.startswith("#") and cutoff(db):
                    raise ResourceError("usage")
                explicit = args.startswith("#") or (action == "analysis" and args.split(None, 1)[:1] == ["全部"])
                task["ids"], args = _select(db, args, action, now)
                # A short-lived newer callback can expire before an older file.
                # Never let a bare command silently fall back to the older one.
                require(explicit or task["ids"] == [self.latest], "missing")
            if action == "analysis":
                task["prompt"] = args or "请查看我上传的附件。"
            elif action == "retry":
                require(not args, "usage")
            elif action in ("save", "fetch"):
                task.update(mobile_files.device(g.store, args))
                require(action != "fetch" or task["path"], "usage")
            elif action == "result":
                with g.store.lock:
                    if relay.is_route(g.session.handoff.route(g.peer)):
                        raise PhoneError(relay.TEXT_ONLY)
                if not args:
                    self.offer = None
                offered = None
                if self.offer and not self.offer.pending and time.monotonic() < self.offer.expires:
                    offered = self.offer.manifest
                task.update(mobile_files.device(g.store, "server"))
                task.update(mobile_files.plan_delivery(g.session, g.peer, args, offered))
            if task["action"] in ("fetch", "result"):
                task["recipient"] = recipient
            return task
        except ResourceError as exc:
            return dict(action="error", code=exc.code)
        except PhoneError:
            raise
        except (AttributeError, ValueError, TypeError, OSError):
            return dict(action="error", code="invalid")

    def purge(self, through=None):
        now = int(time.time())
        if through is None and time.monotonic() < self.next_purge:
            return
        self.next_purge = time.monotonic() + 15
        with self.g.lock, self.g.db as db:
            if through is not None:
                db.execute("DELETE FROM mobile_inbox WHERE n<=?", (through,))
            db.execute("DELETE FROM mobile_inbox WHERE expires<=?", (now,))
            keep = {r[0] for r in db.execute("SELECT n FROM mobile_inbox")}
        for n in set(self.cache) - keep:
            del self.cache[n]

    def listed(self, rid, sent):
        # A failed or partial listing cannot authorize a subsequent number.
        # A stop, switch or newer list can retire the offer during the send.
        with self.g.lock:
            if self.offer and self.offer.pending == rid:
                self.offer = _Offer(self.offer.manifest, "", time.monotonic() + 900) if sent else None

    def revoke(self):
        """Under the gateway lock, retire queued, preparing and active downloads."""
        g = self.g
        service = getattr(g.store, "mobile_downloads", None)
        if service:
            service.revoke(g.channel, g.peer)
        # Cancellation must survive a restart, even when there is no queue
        # slot for its confirmation. Never clear an existing claim.
        g.db.execute("UPDATE pending SET file_task=?,receipt_pending=0 WHERE command=? "
                     "AND chat IS NULL AND body GLOB '/临时下载*'",
                     (json.dumps(dict(action="error", code="cancelled")), COMMAND))

    def live(self, row):
        g = self.g
        require(not g.ending() and g.valid(row["hook"], row["expires"]) and g.peer, "cancelled")
        require(g._authorized(), "denied")
        if g._stop_waiting.is_set():
            with g.lock:
                require(not g.db.execute("SELECT 1 FROM pending WHERE body='/停止' AND rowid>?",
                                         (row["rowid"],)).fetchone(), "cancelled")
        return True

    def _item(self, n):
        with self.g.lock:
            item = self.g.db.execute("SELECT * FROM mobile_inbox WHERE n=? AND expires>?",
                                     (n, int(time.time()))).fetchone()
        require(item, "missing")
        return item

    def _read(self, n, check, *, refresh=False):
        check()
        item = self._item(n)
        source = json.loads(item["source"])
        if n in self.cache and not refresh:
            return item["name"], self.cache[n]
        data = self.g.media.fetch(source, check)
        media.size(len(data))
        require(source.get("size", len(data)) == len(data), "checksum")
        if source["image"]:
            ext = media.image_extension(data)
            require(ext, "invalid_image")
            name = f"IMG-{item['rid'][:12]}.{ext}"
        else:
            name = media.safe_name(source["name"])
        digest = hashlib.sha256(data).hexdigest()
        require(item["sha"] is None or item["sha"] == digest, "changed")
        check()
        with self.g.lock, self.g.db as db:
            require(db.execute("UPDATE mobile_inbox SET name=?,size=?,sha=? WHERE n=? AND expires>? "
                               "AND (sha IS NULL OR sha=?)",
                               (name, len(data), digest, n, int(time.time()), digest)).rowcount, "changed")
        self.cache[n] = data
        self.cache.move_to_end(n)
        while sum(map(len, self.cache.values())) > 2 * MAX_MEDIA:
            self.cache.popitem(last=False)
        return name, data

    def inputs(self, row, task):
        total, result = 0, []
        for n in task["ids"]:
            try:
                name, data = self._read(n, lambda: self.live(row))
            except ResourceError as exc:
                if len(task["ids"]) == 1 or exc.code == "cancelled":
                    raise
                raise PhoneError(f"#{n} {self._read_error(n, exc.code)}") from None
            total += len(data)
            require(total <= MAX_AI, "ai_limit")
            require(not workspace._KEY.search(data), "denied")
            result.append({"name": name, "data": base64.b64encode(data).decode("ascii")})
        return result

    @staticmethod
    def _read_error(n, code):
        if code in ("missing", "changed", "too_large", "invalid_image", "invalid_name",
                    "cancelled", "denied", "media_crypto"):
            return error(code)
        return error(code) + f"\n可发送 /重试 #{n} 重新下载，或重新上传。"

    def _claim(self, row):
        self.live(row)
        with self.g.lock, self.g.db as db:
            require(db.execute("UPDATE pending SET file_claim=1 WHERE rid=? AND NOT file_claim",
                               (row["rid"],)).rowcount, "uncertain")

    def _save(self, row, task):
        n, = task["ids"]
        item = self._item(n)
        old, claimed = row["file_task"], row["file_claim"]
        state = task.get("save")

        def check():
            self.live(row)
            require(time.time() < item["expires"], "missing")
            return True

        def checkpoint(plan):
            nonlocal old, claimed
            check()
            encoded = json.dumps(dict(task, save=plan))
            # Commit before the first device write and before publication.
            # A stale worker must never replace a newer transfer or claim.
            with self.g.lock, self.g.db as db:
                require(db.execute("UPDATE pending SET file_claim=1,file_task=? "
                                   "WHERE rid=? AND file_claim=? AND file_task=?",
                                   (encoded, row["rid"], claimed, old)).rowcount, "save_uncertain")
            old, claimed = encoded, 1

        def can_abort():
            # A different worker may already own the committed checkpoint.
            # An obsolete failure must not discard that worker's staging file.
            if not self.g._authorized():
                return False
            try:
                with self.g.lock:
                    return self.g.db.execute("SELECT 1 FROM pending WHERE rid=? AND file_claim=1 AND file_task=?",
                                             (row["rid"], old)).fetchone() is not None
            except sqlite3.Error:
                return False

        device = mobile_files.Device(self.g.store, task, check)
        device.live()
        if claimed:
            require(isinstance(state, dict) and item["sha"] and state.get("sha256") == item["sha"]
                    and state.get("size") == item["size"] and state.get("name") == item["name"], "save_uncertain")
        else:
            require(state is None, "save_uncertain")
        name, data = (item["name"], None) if claimed else self._read(n, device.live)

        def recover():
            original, body = self._read(n, device.live)
            require(original == name, "changed")
            return body

        try:
            target = device.save(name, data, can_abort=can_abort, checkpoint=checkpoint,
                                 resume=state, recover=recover)
        except ResourceError as exc:
            if exc.code == "uncertain":
                raise ResourceError("save_uncertain") from None
            raise
        label = {"windows": "Windows", "mac": "Mac", "server": "服务器"}[device.role]
        count = len(data) if data is not None else state["size"]
        return f"已保存到 {label} 的 {target}，共 {count} 字节。"

    def _list(self, through):
        with self.g.lock:
            files = self.g.db.execute("SELECT n,name,size FROM mobile_inbox WHERE n<=? AND expires>? ORDER BY n",
                                      (through, int(time.time()))).fetchall()
        lines = [f"#{n} {name}（{count} 字节）" if name else f"#{n} 尚未下载，可发 /重试 #{n}"
                 for n, name, count in files]
        extra = _DOWNLOAD_HELP if getattr(self.g.store, "mobile_downloads", None) else ""
        return ("\n".join(lines) if lines else "当前没有暂存附件。") + "\n\n" + HELP + extra

    def execute(self, row):
        g, task = self.g, json.loads(row["file_task"])
        action = task["action"]

        def check():
            self.live(row)
            if action == "download":
                # A revoke can arrive after the worker has read this row.
                # Also honor revocations queued by an older server.
                with g.lock:
                    require(g.db.execute("SELECT 1 FROM pending WHERE rid=? AND file_task=?",
                                         (row["rid"], row["file_task"])).fetchone(), "cancelled")
                    require(not g.db.execute("SELECT 1 FROM pending WHERE command=? "
                                             "AND body='/撤销下载' AND rowid>?",
                                             (COMMAND, row["rowid"])).fetchone(), "cancelled")
            return True

        check()
        if row["file_claim"]:
            require(action != "download", "download_interrupted")
            require(action == "save" and isinstance(task.get("save"), dict), "uncertain")
        if action == "error":
            return error(task["code"])
        if action in ("download", "revoke"):
            service = getattr(g.store, "mobile_downloads", None)
            require(service, "download_disabled")
            if action == "revoke":
                service.revoke(g.channel, g.peer)
                return "本次私聊的临时下载已撤销。"
            self._claim(row)
            return service.issue(g, task, row["expires"], check)
        if action == "list":
            return self._list(task["cutoff"])
        if action == "clear":
            self.purge(task["cutoff"])
            return "已清空此前暂存的附件。已保存或提交给 AI 的文件不受影响。"
        if action in ("receive", "retry"):
            n = task["ids"][0]
            try:
                name, data = self._read(n, check, refresh=action == "retry")
            except ResourceError as exc:
                return self._read_error(n, exc.code)
            count = len(data)
            remaining = max(0, self._item(n)["expires"] - int(time.time()))
            lifetime = (f"还可暂存约 {remaining // 60} 分钟" if remaining >= 60 else f"约 {remaining} 秒后过期")
            return (f"已接收 #{n} {name}（{count} 字节）。\n"
                    f"发 /保存 #{n} W 保存到 Windows，或 /分析 #{n} 加上要求交给 AI。"
                    f"{lifetime}，发 /文件 查看全部操作。")
        if action == "save":
            try:
                return self._save(row, task)
            except (ResourceError, OSError, KeyError, TypeError, ValueError):
                # On restart, publication may already have happened. A
                # missing attachment or changed device cannot disprove it.
                if row["file_claim"] and task["save"].get("ready") is not False:
                    raise ResourceError("save_uncertain") from None
                raise
        if action == "fetch":
            device = mobile_files.Device(g.store, task, check)
            try:
                name, data = device.read()
            except ResourceError as exc:
                if exc.code == "too_large":
                    return self._oversize()
                raise
            authorized = device.live
        elif action == "result":
            server = mobile_files.Device(g.store, task, check)
            server.live()
            try:
                artifact = mobile_files.deliver(g.session, g.peer, task)
            except ResourceError as exc:
                if exc.code == "too_large":
                    return self._oversize()
                raise
            if isinstance(artifact, str):
                server.live()
                with g.lock:
                    self.offer = _Offer(task["manifest"], row["rid"])
                return artifact
            name, data = artifact

            def authorized():
                server.live()
                mobile_files.selection(g.session, g.peer, task)
                return True
        else:
            raise ResourceError("invalid")
        require(not workspace._KEY.search(data), "denied")
        authorized()
        self._claim(row)
        g.media.send(row["hook"], g.peer, task["recipient"], name, data, authorized)
        count = len(data)
        return f"平台已受理 {name}（{count} 字节）。如未收到，请核对后重发取件命令。"

    def _oversize(self):
        if getattr(self.g.store, "mobile_downloads", None):
            return "文件超过 20 MiB，未自动创建下载链接。" + _DOWNLOAD_HELP
        return "文件超过 20 MiB。" + error("download_disabled")
