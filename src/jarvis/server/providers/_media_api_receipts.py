"""Private single-use receipts. No prompt, price, canvas name or result URL."""
from contextlib import contextmanager
import hashlib

from ...resources import files_paths as fs
from ...resources.protocol import valid_binding
from ..conversations.store import ChangeConflict
from ..values import require
from . import _profile, _registry
from ._media_catalog_task import valid_id


MISSING = "未找到本机登记身份的媒体任务，请核对请求编号"
USED = "媒体预览已失效或已使用，请核实提交情况并重新预览"


def workflow_key(value):
    require(valid_id(value))
    return hashlib.sha256(value.encode("ascii")).hexdigest()


class Receipts:
    def __init__(self, state, root, device, owner, check):
        self.lock, self.root = state.lock, root
        self.device, self.owner, self.check = device, owner, check

    @contextmanager
    def _db(self, *, read=False):
        # Serialize private DB initialization with text settings, never network I/O.
        with self.lock, _registry.database(self.root) as db:
            self.check()
            if read:
                db.execute("PRAGMA query_only=ON")
                require(db.execute("""SELECT 1 FROM sqlite_master
                                      WHERE type='table' AND name='media_receipts'""").fetchone(), MISSING)
            else:
                db.execute("""CREATE TABLE IF NOT EXISTS media_receipts(
                    request_id TEXT PRIMARY KEY, device TEXT NOT NULL, owner TEXT NOT NULL,
                    binding TEXT NOT NULL, workflow TEXT NOT NULL, task_id TEXT UNIQUE)""")
            yield db
            self.check()

    def reserve(self, request_id, binding, workflow, prompt):
        # A NULL task_id means the outcome is uncertain, including after a crash.
        # It is never a reason to send again. The transaction commits before RPC.
        require(valid_binding(binding))
        with self._db() as db:
            # As with a text request, a prompt must never forward another saved
            # profile's API key. Check the current registration at send time.
            _, rows = _registry.load(db, self.device, self.owner)
            require(not any(_profile.contains_key(p["apiKey"], prompt) for p in rows.values()),
                    "请核对工作流、模型、提示词、参数及本次费用")
            inserted = db.execute(
                """INSERT OR IGNORE INTO media_receipts
                   (request_id,device,owner,binding,workflow) VALUES(?,?,?,?,?)""",
                (request_id, self.device, self.owner, binding, workflow_key(workflow)))
            if not inserted.rowcount:
                raise ChangeConflict(USED)

    def attach(self, request_id, task_id):
        require(valid_id(task_id))
        with self._db() as db:
            # A provider returning an earlier task ID cannot transfer its ownership.
            updated = db.execute(
                """UPDATE media_receipts SET task_id=?
                   WHERE request_id=? AND device=? AND owner=? AND task_id IS NULL""",
                (task_id, request_id, self.device, self.owner))
            require(updated.rowcount == 1)

    def find(self, request_id):
        # Checking a pasted ID on a fresh device must not initialize storage.
        try:
            fs.regular(fs.metadata(self.root / ".secrets" / _registry._NAME))
        except (FileNotFoundError, fs.ResourceError):
            raise ValueError(MISSING) from None
        with self._db(read=True) as db:
            row = db.execute(
                """SELECT binding,workflow,task_id FROM media_receipts
                   WHERE request_id=? AND device=? AND owner=?""",
                (request_id, self.device, self.owner)).fetchone()
            require(row and valid_binding(row[0]) and valid_binding(row[1])
                    and (row[2] is None or valid_id(row[2])), MISSING)
            return row
