"""Read-only Linux workflow lookup and a terminal-safe immutable source review."""
from __future__ import annotations

from contextlib import closing
from hashlib import sha256
import json
import os
import sqlite3
import stat

from ..resources import protocol
from ..resources.files_paths import require
from . import setup
from .workflows._source_target import lookup


def _bindings(config):
    data = setup.checked(json.loads(setup.read_config(config), object_pairs_hook=setup._unique))
    result = {"server": protocol.binding(data["server"])}
    # Match Gate._scope without starting a listener or opening TLS private keys.
    for entry in data["devices"]:
        role = entry["id"]
        fields = ["Jarvis Desktop 2", data["server"], role, entry["install"], entry["fingerprint"]]
        scope = sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()
        result[role] = protocol.binding(scope)
    return result


def _checked(path, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    require(kind and info.st_uid == os.geteuid() and not info.st_mode & 0o022, "denied")
    return info


def _lookup(args):
    root, config = args.root.absolute(), args.config.absolute()
    require(root.resolve(strict=True) == root, "denied")
    folder, path = _checked(root, directory=True), root / "jarvis.db"
    main = _checked(path)
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            _checked(root / (path.name + suffix))
        except FileNotFoundError:
            pass
    current = _bindings(config)
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            target = lookup(db, current, "server", args.run, args.step)
    except sqlite3.Error:
        raise protocol.ResourceError("io") from None
    require(os.path.samestat(folder, _checked(root, directory=True))
            and os.path.samestat(main, _checked(path)), "changed")
    return target


def _list(proposal):
    review = proposal.review
    print("GitHub", review.repo, review.branch or "默认分支", review.commit)
    print("工作流", review.workflow, "运行", review.run, "步骤", review.step)
    print("服务器项目", ascii(review.root), review.recipe)
    print("工具", *(ascii(tool) for tool, _ in proposal.tools))
    print("来源标识", review.origin)
    print("源码 SHA-256", review.digest)
    print("纳入文件", len(review.files), "共", review.size, "字节")
    previous = {}
    if proposal.baseline:
        commit, digest, hashes = proposal.baseline
        print("对比上次授权", commit, digest)
        previous = dict(hashes)
    for i, (name, data) in enumerate(review.files, 1):
        digest = sha256(data).hexdigest()
        prior = previous.pop(name, None)
        tag = ("新增" if not prior else "相同" if prior == digest else "修改") if proposal.baseline else ""
        print(i, tag, ascii(name), len(data), digest)
    for name in previous:
        print("已删除", ascii(name))


def _files(proposal):
    files = proposal.review.files
    _list(proposal)
    while True:
        value = input("输入文件编号查看原始字节，L 重列，回车进入授权确认，Q 取消。").strip().lower()
        if not value or value == "q":
            return not value
        if value == "l":
            _list(proposal)
        elif value.isascii() and value.isdigit() and len(value) <= 4 and 1 <= int(value) <= len(files):
            name, data = files[int(value) - 1]
            print(ascii(name), "字节数", len(data), "SHA-256", sha256(data).hexdigest())
            # Escape every control byte, including CR, ANSI and Unicode formatting.
            for at in range(0, len(data), 4096):
                print(at, repr(data[at:at + 4096]))
                if at + 4096 < len(data) and input("回车继续，其他输入返回文件列表。"):
                    break


def review_source(service, args, explain):
    target = _lookup(args)
    if target.large:
        print("GitHub", target.fields["repo"], target.fields["commit"])
        if input("本次审核会重新下载整个压缩包，最多 256 MiB。输入 YES 下载，回车取消。").strip() != "YES":
            print("已取消。")
            return 1
        require(_lookup(args) == target, "changed")
    print("正在重新获取登记的公开仓库提交，并校验工作流已记录的摘要。")
    try:
        review = target.read(lambda: True)
    except protocol.ResourceError as exc:
        messages = {
            "github_archive_optin": "仓库超过常规下载限制。请编辑工作流，按需允许大仓库下载，再等待新的分支更新。",
            "github_archive_limit": "仓库超过大仓库限制。压缩包最多 256 MiB，解压总量最多 320 MiB。",
            "github_archive_budget": "大仓库下载已达到每小时 8 次的限制，请稍后重试。",
            "github_archive_busy": "已有两个大仓库正在下载，请稍后重试。",
        }
        if exc.code not in messages:
            raise
        print(messages[exc.code])
        return 1
    require(_lookup(args) == target, "changed")
    proposal = service.inspect_source(review)
    if not _files(proposal):
        print("已取消。")
        return 1
    print("只使用列出的文件。批准会在服务器私有目录保存此提交的只读源码，不覆盖项目目录。")
    print("本机上匹配仓库、分支、提交、摘要、项目和操作的工作流可复用此次授权，直至撤销。")
    explain(review.recipe, proposal.previous, args.retain_artifacts)
    print("GitHub", review.repo, review.branch or "默认分支", review.commit)
    print(review.recipe, ascii(review.root), "授权指纹", proposal.stamp)
    if input("输入授权指纹前 12 位确认批准，按回车取消。").strip() != proposal.stamp[:12]:
        print("已取消。")
        return 1
    require(_lookup(args) == target, "changed")
    print("权限编号", service.approve_source(proposal, retain=args.retain_artifacts))
    print("请由工作流创建者在原设备打开此次运行，点击“复核结果”继续。")
    return 0
