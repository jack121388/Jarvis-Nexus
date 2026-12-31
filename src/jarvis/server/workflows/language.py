"""Offline, side-effect free natural-language drafts for the workflow editor."""

from __future__ import annotations

import re
import unicodedata

from ..values import require
from ._language_time import ZONE_NAME, _number, schedule
from ._step_paths import path
from ._trigger_github import validate as validate_repository
from .validation import validate

_INPUT = "请用 1 至 512 个字符描述工作流，不要包含命令、密码或令牌"
_UNSUPPORTED = "无法安全识别这项操作，请在编辑器中选择支持的步骤"
_TRIGGER = "请说明一个触发条件，例如每天早上九点，或选择手动触发"
_ROLE = "请为每个步骤明确选择一台设备"
_PATH = "请用双引号标出绝对路径，或在编辑器中单独填写"
_METRIC = "请明确一项资源指标、比较方式和百分比，例如磁盘剩余不足 20%"
_REPO = "请提供公开的 GitHub 仓库，格式为所有者/仓库名"
_CHANNEL = "通知只按已授权渠道和免打扰设置发送。请在通知设置中确认接收渠道。"

_HEALTH = {"server": "检查服务器运行情况", "windows": "检查 Windows 运行情况", "mac": "检查 Mac 运行情况"}
_ALERTS = {"task": "主任务完成提醒", "device": "设备连接状态提醒", "file": "文件变化提醒",
           "github": "GitHub 仓库更新提醒", "metric": "资源用量提醒"}
_ROLE_NAMES = re.compile(
    r"(?P<server>服务器|服务端|(?<![a-z])server(?![a-z]))|"
    r"(?P<windows>微软电脑|(?<![a-z])win(?:dows)?(?![a-z]))|"
    r"(?P<mac>苹果电脑|(?<![a-z])mac(?:os|book)?(?![a-z]))", re.I)
_ALL = re.compile(r"(?:所有|全部|各台|三台|每台|全)的?\s*(?:设备|机器|电脑)|all (?:devices|hosts|machines)", re.I)
_URL = re.compile(r"(?<![\w@.])https://github\.com/([a-z0-9-]+/[\w.-]+?)/?(?=$|[\s，。,:]|[^\x00-\x7f])",
                  re.I | re.ASCII)
_REPOSITORY = re.compile(r"(?<![\w./-])([a-z0-9-]+/[\w.-]+)(?![\w./-])", re.I | re.ASCII)
_BRANCH = re.compile(r"(?:分支|branch)\s*[:=]?\s*([a-z0-9_./-]+)", re.I | re.ASCII)
_QUOTED = re.compile(r'"([^"]+)"|“([^”]+)”')
_FORBIDDEN = re.compile(
    r"密码|令牌|口令|密钥|删除|覆盖|清理|格式化|关机|解锁|卸载|安装|上传|支付|下单|部署|"
    r"命令|脚本|不要|禁止|取消|不再|无需|别再|不允许|跳过|忽略|排除|除了|失败|异常|否则|"
    r"短信|邮件|(?:仅|只)(?:用|向|通过|发到|发往)?\s*(?:微信|钉钉)|"
    r"(?:不|别|勿)\s*(?:执行|检查|触发|发送|通知|备份|重启|同步|构建|测试|提醒)|"
    r"(?<![a-z])(?:passw(?:or)?d|secret|token|api[_ -]?key|delete|remove|overwrite|shutdown|"
    r"install|deploy|run command|sudo|powershell|cmd|bash|ssh|curl|wget|eval|never|don't|not|without|"
    r"skip|except|exclude|unless|fail(?:s|ed|ure)?|else|email|sms|telegram|only)(?![a-z])|[;$|\x60{}]|&&|<<|>>", re.I)
_CREDENTIAL = re.compile(r"(?<![a-z0-9])(?:gh[pousr]_|github_pat_|xox[baprs]-|sk-)[a-z0-9_-]{8,}|"
                         r"(?:password|token|api[_ -]?key|secret)\s*[:=]", re.I)


def _roles(text):
    return [m.lastgroup for m in _ROLE_NAMES.finditer(text)]


def _device(text, questions):
    roles = set(_roles(text))
    require(len(roles) <= 1 and not _ALL.search(text), _ROLE)
    if not roles:
        questions.append("请选择触发条件所关联的设备")
    return next(iter(roles), "")


def _absolute(role, value):
    # Check quoted values even in an otherwise incomplete draft.
    return path(role or ("server" if value.startswith("/") else "windows"), value) if value else ""


def _extract(text):
    paths = []

    def quoted(match):
        paths.append(match[1] or match[2])
        return " "

    text = _QUOTED.sub(quoted, text)
    require(len(paths) <= 2 and not re.search(r'["“”]', text), _PATH)
    text = " ".join(text.translate(str.maketrans("０１２３４５６７８９：％，＋－", "0123456789:%,+-")).split())
    require(not _FORBIDDEN.search(text), _UNSUPPORTED)
    repos, branch = [], ""
    if "github" in text.lower():
        def repo(m):
            repos.append(m[1])
            return " GitHub " if m[0].lower().startswith("https:") else " "

        text = _URL.sub(repo, text)
        if re.search(r"分支|branch", text, re.I):
            branches = list(_BRANCH.finditer(text))
            require(len(branches) == 1, "请在仓库名后用“分支 main”这样的格式指定分支")
            branch = branches[0][1]
            text = _BRANCH.sub(" ", text)
        text = _REPOSITORY.sub(repo, text)
        require(len(repos) <= 1 and not re.search(r"[:/\\?@#]|github\.", text, re.I)
                and (repos or not branch), _REPO)
        if repos:
            validate_repository({"repo": repos[0], "branch": branch})
    require(not re.search(r"[/\\]", ZONE_NAME.sub(" ", text)), _PATH)
    return text, paths, repos[0] if repos else "", branch


def _metric(text, questions):
    metrics = [key for key, words in (
        ("cpu", r"cpu|处理器"), ("gpu", r"gpu|显卡"), ("memory", r"内存|memory|(?<![a-z])ram(?![a-z])"),
        ("disk", r"磁盘|硬盘|存储空间|disk"), ("battery", r"电池|电量|battery"),
    ) if re.search(words, text, re.I)]
    ops = {"gte": "不低于|不少于|至少|达到|大于等于|>=|≥|at least",
           "lte": "不超过|不高于|至多|小于等于|<=|≤|at most",
           "lt": "不足|少于|低于|小于|<|below|under|less than",
           "gt": "超过|高于|大于|>|above|over|more than"}
    compare = re.compile("|".join(f"(?P<{key}>{words})" for key, words in ops.items()), re.I)
    comparisons = list(compare.finditer(text))
    values = re.findall(r"(?<![0-9.+-])([0-9]{1,3})\s*%|百分之([一二两三四五六七八九十]+)", text)
    require(len(metrics) == len(values) == len(comparisons) == 1, _METRIC)
    metric, op = metrics[0], comparisons[0].lastgroup
    percent = _number(values[0][0] or values[0][1])
    spare = re.search("剩余|可用|空闲|空余|(?:磁盘|硬盘|空间|容量)不足|remaining|free|available", text, re.I)
    used = re.search("已用|占用|使用率|used|usage", text, re.I)
    require(not (spare and used), _METRIC)
    if (spare and metric != "battery") or (used and metric == "battery"):
        percent = 100 - percent
        op = {"lt": "gt", "gt": "lt", "lte": "gte", "gte": "lte"}[op]
    require(1 <= percent <= 100 and (percent < 100 or op != "gt"), _METRIC)
    return dict(kind="metric", role=_device(text, questions), metric=metric, op=op, percent=percent)


def _trigger(text, offset, zone, paths, repo, branch, warnings, questions):
    calendar = schedule(text, offset, zone, warnings, questions)
    download = re.search(r"下载\s*(?:任务)?(?:已)?(?:完毕|结束|完成|好)|download.{0,15}(?:finish|complet)", text, re.I)
    file_event = download or re.search(r"(?:文件|目录|file|folder).{0,32}(?:变动|变化|变更|修改|更新|change)", text, re.I)
    task = re.search(r"(?:任务|task).{0,48}(?:完成|结束|complet|finish)",
                     text[:download.start()] + text[download.end():] if download else text, re.I)
    online = re.search(r"上线|重新连接|恢复连接|comes? online|(?<![a-z])connects?", text, re.I)
    offline = re.search(r"离线|掉线|断开连接|go(?:es)? offline|disconnects?", text, re.I)
    github = re.search(r"github", text, re.I)
    metric = re.search(r"%|百分之", text)
    manual = re.search(r"手动|手工|manually|manual trigger", text, re.I)
    require(sum(bool(t) for t in (calendar, file_event, task, online, offline, github, metric, manual)) == 1, _TRIGGER)
    if calendar:
        return calendar
    if manual:
        return {"kind": "manual"}
    if github:
        require(re.search("更新|变化|变更|推送|提交|push|update|change|commit", text, re.I), _TRIGGER)
        if not repo:
            questions.append(_REPO)
        warnings.append("仅监测公开仓库的分支更新。首次检查建立基准，不会拉取或执行远程代码。")
        return dict(kind="github", repo=repo, branch=branch)
    if metric:
        return _metric(text, questions)
    if task:
        ids = re.findall(r"(?<![0-9a-z])[0-9a-f]{32}(?![0-9a-z])", text, re.I)
        every = re.search(r"(?:所有|任意|任何|每个|全部)(?:的|一个)?主?任务|(?:all|any|every) (?:primary )?tasks?", text, re.I)
        require((len(ids) == 1 and not every) or (not ids and every),
                "请填写任务编号，或明确指定任意主任务完成后触发")
        return dict(kind="task", task=ids[0].lower() if ids else "")
    event = online or offline or file_event
    role = _device(text[:event.end()], questions)
    if online or offline:
        require(role != "server", "设备上下线触发仅支持 Windows 和 Mac")
        return dict(kind="device", role=role, state="online" if online else "offline")
    file = _absolute(role, paths.pop(0)) if paths else ""
    if not file:
        questions.append("请填写下载完成后的文件绝对路径" if download else "请填写要监测的文件或目录绝对路径")
    if download:
        warnings.append("仅在新文件或变更后的文件连续两次检查保持稳定时触发。下载暂停也可能触发，无法保证下载已完成。")
    else:
        warnings.append("仅监测所选文件或目录本身的创建、变化和移除，不递归监测目录内容。")
    return dict(kind="file", role=role, path=file, mode="settled" if download else "change")


def _transfer(text, paths, questions):
    parts = re.split(r"(?<![一二三四五六日天])(?:到|至)|(?<![a-z])(?:to|into|onto)(?![a-z])|->", text, flags=re.I)
    require(len(parts) <= 2 and not _ALL.search(text), _ROLE)
    ends = [_roles(part) for part in parts]
    require(all(len(group) <= 1 for group in ends), _ROLE)
    source = ends[0][0] if ends[0] else ""
    target = ends[1][0] if len(ends) == 2 and ends[1] else ""
    if not source or not target:
        questions.append("请选择来源设备和目标设备")
    if len(paths) < 2:
        questions.append("请填写源文件或项目目录和已存在的目标目录，多个项目可逐项添加步骤")
    require(len(paths) in (0, 2), _PATH)
    src, dst = paths or ("", "")
    return source, dict(source=_absolute(source, src), target=target, destination=_absolute(target, dst))


def _steps(text, trigger, paths, warnings, questions):
    steps = []

    def add(action, name, role, params=None, needs=None):
        key = f"s{len(steps) + 1}"
        steps.append(dict(id=key, action=action, role=role, name=name, params=params or {}, needs=needs or []))
        return key

    notify = re.search("通知|提醒|告知|发消息|汇报|报告|notify|alert|report", text, re.I)
    health = re.search("检查|巡检|体检|健康|诊断|排查|运行情况|health|inspect|check(?!sum)", text, re.I)
    backup = re.search("备份|back ?up", text, re.I)
    sync = re.search("同步|sync", text, re.I)
    build = re.search("构建|编译|build|compile", text, re.I)
    test = re.search("测试|(?<![a-z])test(?:s|ing)?(?![a-z])|ctest", text, re.I)
    verify = re.search("校验|验证文件|verify|checksum", text, re.I)
    restart = re.search("重启|重新启动|restart", text, re.I)
    service = re.search(r"(?<![a-z])jarvis\s*(?:服务器)?(?:服务(?!器)|service(?![a-z]))", text, re.I)
    require(not restart or (service and not health), _UNSUPPORTED)
    require(not (test and build and test.start() < build.start()), _UNSUPPORTED)
    require(not re.search(r"或|(?<![a-z])or(?![a-z])", text, re.I), _UNSUPPORTED)
    for clause in re.split(r"并且?|然后|接着|(?<![a-z])then(?![a-z])", text, flags=re.I)[1:]:
        require(re.search(r"通知|提醒|告知|发消息|汇报|报告|测试|构建|检查|校验|验证文件|"
                          r"notify|alert|report|test|build|check|verify", clause, re.I), _UNSUPPORTED)
    if re.search("拉取|克隆|pull|clone", text, re.I):
        require(trigger["kind"] == "github" and (build or test), _UNSUPPORTED)
        warnings.append("未加入自动拉取步骤。构建和测试只使用本机获批的项目内容，请先确认本机版本与期望的提交一致。")
    if service:
        health = None
    primary = sum(bool(t) for t in (backup, sync, build or test, verify, service, health))
    require(primary == 1 or (not primary and notify), _UNSUPPORTED)
    if backup or sync:
        role, params = _transfer(text, paths, questions)
        add("backup" if backup else "sync", "备份项目或文件" if backup else "单向同步文件", role, params)
        paths = []
    elif service:
        require((restart or re.search("状态|健康|检查|health|check|status", text, re.I))
                and not (_roles(text) and set(_roles(text)) != {"server"}), _UNSUPPORTED)
        if restart:
            warnings.append("重启会中断 Jarvis 连接，仅适用于安装向导配置的服务器服务，需另行授权。")
        add("service", "重启 Jarvis 服务" if restart else "检查 Jarvis 服务", "server",
            dict(service="jarvis-server", operation="restart" if restart else "health"))
    elif health or build or test or verify:
        roles = list(dict.fromkeys(_roles(text)))
        if health and trigger["kind"] in ("device", "file"):
            roles = list(dict.fromkeys(_roles(text[health.end():]))) or roles
        if health and _ALL.search(text):
            roles = list(_HEALTH)
        elif health and not roles and re.search("自动选择|自动分配|auto[ -]?select", text, re.I):
            roles = ["auto"]
        if not roles:
            questions.append(_ROLE)
            roles = [""]
        role = roles[0]
        require(health or len(roles) == 1, _ROLE)
        if health:
            for device in roles:
                add("health", _HEALTH.get(device, "检查设备运行情况"), device)
            if re.search("原因|排查|诊断|cause|diagnos", text, re.I):
                warnings.append("检查只采集设备资源使用情况，不会扫描个人文件或推断故障根因。可在运行记录中查看指标。")
        elif verify:
            file = _absolute(role, paths.pop(0)) if paths else ""
            if not file:
                questions.append("请填写需要校验的文件绝对路径")
            params = {"path": file}
            hashes = re.findall(r"(?<![a-z0-9])[0-9a-f]{64}(?![a-z0-9])", text, re.I)
            if hashes or re.search(r"sha-?[0-9]+|校验值|哈希|摘要|[a-f0-9]{33,}", text, re.I):
                require(len(hashes) == 1, "请输入 64 位十六进制的 SHA-256 校验值")
                params["sha256"] = hashes[0].lower()
            add("verify", "校验文件", role, params)
        else:
            root = _absolute(role, paths.pop(0)) if paths else ""
            if not root:
                questions.append("请填写已在执行设备上授权的本地项目目录")
            recipes = [key for key, expr in (("python", "python"), ("cmake", "cmake|ctest"))
                       if re.search(expr, text, re.I)]
            require(len(recipes) <= 1, "请为构建和测试选择同一种项目类型")
            if not recipes:
                questions.append("请选择 Python 或 CMake 对应的构建和测试方案")
            warnings.append("执行设备必须另行批准当前项目内容及所选方案。")
            previous = []
            for action, name, requested in (("build", "构建项目", build), ("test", "测试项目", test)):
                if requested:
                    recipe = recipes[0] + "-" + action if recipes else ""
                    previous = [add(action, name, role, dict(root=root, recipe=recipe), previous)]
    require(not paths, _PATH)
    if notify:
        warnings.append(_CHANNEL)
        if re.search("微信|钉钉|wechat|weixin|dingtalk", text, re.I):
            warnings.append("此步骤仅发送脱敏的工作流状态，不能指定唯一渠道，也不保证手机送达。")
        add("notify", "通知工作流结果", "server", needs=[s["id"] for s in steps])
    return steps


def _title(trigger, steps):
    if steps[0]["action"] == "notify":
        if trigger.get("mode") == "settled":
            return "下载文件稳定后提醒"
        return _ALERTS.get(trigger["kind"], steps[0]["name"])
    if trigger["kind"] == "github" and [s["action"] for s in steps[:2]] == ["build", "test"]:
        return "GitHub 仓库更新后构建和测试"
    if sum(s["action"] == "health" for s in steps) == 3:
        return "检查所有设备的运行情况"
    return steps[0]["name"]


def draft(text, offset=0, zone=""):
    """Produce editable values only. Missing fields stay empty and prevent validation."""
    require(type(text) is str and 1 <= len(text) <= 512 and text.strip()
            and not _CREDENTIAL.search(text)
            and not any(c not in "\r\n\t" and (unicodedata.category(c).startswith("C")
                        or unicodedata.category(c) in ("Zl", "Zp")) for c in text), _INPUT)
    require(type(offset) is int and -720 <= offset <= 840
            and type(zone) is str and len(zone) <= 80 and (not zone or re.fullmatch(
                r"[a-zA-Z0-9_+-]+(?:/[a-zA-Z0-9_+-]+){0,3}", zone)), "请核对工作流时区")
    warnings, questions = [], []
    text, paths, repo, branch = _extract(text)
    trigger = _trigger(text, offset, zone, paths, repo, branch, warnings, questions)
    steps = _steps(text, trigger, paths, warnings, questions)
    require(steps, _UNSUPPORTED)
    definition = dict(name=_title(trigger, steps), trigger=trigger, steps=steps)
    if not questions:
        definition = validate(definition)
    return dict(definition=definition, warnings=warnings, questions=questions)
