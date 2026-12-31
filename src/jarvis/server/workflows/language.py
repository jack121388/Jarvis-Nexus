"""Offline, side-effect free natural-language drafts for the workflow editor."""

from __future__ import annotations

import re
import unicodedata

from ..values import require
from . import _language_projects as projects
from ._language_phrases import UNSUPPORTED as _UNSUPPORTED, normalize
from ._language_time import ZONE_NAME, _number, schedule
from ._step_paths import path
from ._trigger_github import validate as validate_repository
from .validation import validate

_INPUT = "请用 1 至 512 个字符描述工作流，不要包含命令、密码或令牌"
_TRIGGER = "请说明一个触发条件，例如每天早上九点，或选择手动触发"
_ROLE = "请为每个步骤明确选择一台设备"
_PATH = "请用双引号标出绝对路径，或在编辑器中单独填写"
_METRIC = "请明确一项资源指标、比较方式和百分比，例如磁盘剩余不足 20%"
_REPO = "请提供公开的 GitHub 仓库，格式为所有者/仓库名"
_CHANNEL = "通知只按已授权渠道和免打扰设置发送。请在通知设置中确认接收渠道。"
_APPROVAL = "请在运行设备上单独批准所用源码和所选方案。"
_SYNC_ROOT = ("同步会把源目录复制到已有的目标目录下。请核对同名子目录中的项目，"
              "同步后内容有变化时，需在接收设备重新批准。")
_OUTCOME = "通知步骤会等待所有前置步骤成功。工作流失败时，系统仍可按通知偏好发送失败提醒。"
_FETCH = ("首次检查只记录当前提交。分支更新后，Jarvis 会下载源码，不改动本地项目。"
          "可使用已批准且完全匹配的本地源码，或在运行设备上单独批准的提交副本。"
          "没有匹配的授权时，工作流会等待复核。")

_HEALTH = {"server": "检查服务器运行情况", "windows": "检查 Windows 运行情况", "mac": "检查 Mac 运行情况"}
_ALERTS = {"task": "主任务完成提醒", "device": "设备连接状态提醒", "file": "文件变化提醒",
           "github": "GitHub 仓库更新提醒", "metric": "资源用量提醒"}
_ROLES = {"服务器": "server", "Windows": "windows", "Mac": "mac"}
_METRICS = {"CPU": "cpu", "GPU": "gpu", "内存": "memory", "磁盘": "disk", "电量": "battery"}
_OPS = {"不低于": "gte", "不超过": "lte", "低于": "lt", "不足": "lt", "超过": "gt"}
_COMPARE = re.compile("|".join(_OPS))
_URL = re.compile(r"(?<![\w@.])https://github\.com/([a-z0-9-]+/[\w.-]+?)/?(?=$|[\s，。,:]|[^\x00-\x7f])",
                  re.I | re.ASCII)
_REPOSITORY = re.compile(r"(?<![\w./-])([a-z0-9-]+/[\w.-]+)(?![\w./-])", re.I | re.ASCII)
_BRANCH_WORD = r"(?:分支|ブランチ|브랜치|(?<![a-z0-9_./-])(?:branch|branche|zweig|rama)(?![a-z0-9_./-]))"
_BRANCH = re.compile(_BRANCH_WORD + r"\s*[:=]?\s*([a-z0-9_./-]+)", re.I | re.ASCII)
_BRANCH_SUFFIX = re.compile(r"(?<![a-z0-9_./-])([a-z0-9_./-]+)\s*" + _BRANCH_WORD, re.I | re.ASCII)
_QUOTED = re.compile(r'"([^"]+)"|“([^”]+)”|「([^」]+)」|『([^』]+)』|«([^»]+)»|„([^“]+)“')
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
    return [_ROLES[word] for word in text.split() if word in _ROLES]


def _device(text, questions):
    roles = set(_roles(text))
    require(len(roles) <= 1 and "所有设备" not in text, _ROLE)
    if not roles:
        questions.append("请选择触发条件所关联的设备")
    return next(iter(roles), "")


def _absolute(role, value):
    # Check quoted values even in an otherwise incomplete draft.
    return path(role or ("server" if value.startswith("/") else "windows"), value) if value else ""


def _arguments(text):
    paths = []

    def quoted(match):
        paths.append(next(s for s in match.groups() if s))
        return " " + projects.SLOT + " "

    text = _QUOTED.sub(quoted, text)
    require(not re.search(r'["“”「」『』«»„]', text), _PATH)
    text = " ".join(text.translate(str.maketrans("０１２３４５６７８９：％，＋－", "0123456789:%,+-")).split())
    require(not _FORBIDDEN.search(text), _UNSUPPORTED)
    return text, paths


def _extract(text, paths):
    require(len(paths) <= 2, _PATH)
    text = " ".join(text.replace(projects.SLOT, " ").split())
    repos, branch = [], ""
    if "github" in text.lower():
        # A sentence can end with the repository or branch name. Keep internal
        # dots (e.g. "org/name.js"), excluding only the sentence terminator.
        text = text.removesuffix(".")

        def repo(m):
            repos.append(m[1])
            return " GitHub " if m[0].lower().startswith("https:") else " "

        text = _URL.sub(repo, text)
        text = re.sub(r"(?i)\bgithub\s*:\s*(?=[a-z0-9-]+/)", "GitHub ", text)
        if re.search(_BRANCH_WORD, text, re.I | re.ASCII):
            suffix = _BRANCH_SUFFIX.search(text)
            if suffix and (suffix[1].lower() in ("the", "on", "for", "github", "repo", "repository") or
                           ("/" in suffix[1] and not _REPOSITORY.search(text[:suffix.start()]) and not repos)):
                suffix = None
            match = suffix or _BRANCH.search(text)
            require(match, "请在仓库名后用“分支 main”这样的格式指定分支")
            branch = match[1]
            text = text[:match.start()] + " " + text[match.end():]
            require(not re.search(_BRANCH_WORD, text, re.I | re.ASCII),
                    "请在仓库名后用“分支 main”这样的格式指定分支")
        text = _REPOSITORY.sub(repo, text)
        require(len(repos) <= 1 and not re.search(r"[:/\\?@#]|github\.", text, re.I)
                and (repos or not branch), _REPO)
        if repos:
            validate_repository({"repo": repos[0], "branch": branch})
    require(not re.search(r"[/\\]", ZONE_NAME.sub(" ", text)), _PATH)
    return normalize(text), repos[0] if repos else "", branch


def _metric(text, questions):
    metrics = [key for term, key in _METRICS.items() if term in text]
    comparisons = _COMPARE.findall(text)
    values = re.findall(r"(?<![0-9.+-])([0-9]{1,3})\s*%|百分之([一二两三四五六七八九十]+)", text)
    require(len(metrics) == len(values) == len(comparisons) == 1, _METRIC)
    metric, op = metrics[0], _OPS[comparisons[0]]
    percent = _number(values[0][0] or values[0][1])
    spare = "剩余" in text or "磁盘 不足" in text
    used = "使用率" in text
    require(not (spare and used), _METRIC)
    if (spare and metric != "battery") or (used and metric == "battery"):
        percent = 100 - percent
        op = {"lt": "gt", "gt": "lt", "lte": "gte", "gte": "lte"}[op]
    require(1 <= percent <= 100 and (percent < 100 or op != "gt"), _METRIC)
    return dict(kind="metric", role=_device(text, questions), metric=metric, op=op, percent=percent)


def _event_scopes(text):
    """Keep an event's device separate from the target of a health check."""
    event = re.search("上线|离线|更新|完成", text)
    action = re.search("检查|诊断", text)
    if not action or not event:
        return text, ""
    if action.start() < event.start():
        # "check Mac when Windows comes online"
        boundary = text.rfind("当", action.end(), event.start())
        return (text[boundary:], text[:boundary]) if boundary >= 0 else (text, "")
    # The target may precede or follow the verb, e.g. Japanese or Korean.
    boundary = event.end()
    if not _roles(text[:boundary]) and "设备" not in text[:boundary]:
        boundary = action.start()
    return text[:boundary], text[boundary:]


def _trigger(text, offset, zone, paths, repo, branch, warnings, questions):
    calendar = schedule(text, offset, zone, warnings, questions)
    download = "下载" in text and "完成" in text
    file_event = download or ("文件" in text and "更新" in text)
    task = "任务" in text and "完成" in text
    online = "上线" in text
    offline = "离线" in text
    github = "GitHub" in text
    metric = re.search(r"%|百分之", text)
    manual = "手动" in text
    require(metric or not _COMPARE.search(text), _METRIC)
    require(all(text.count(term) <= 1 for term in ("下载", "任务", "更新", "上线", "离线", "完成", "手动")), _TRIGGER)
    require(sum(bool(t) for t in (calendar, file_event, task, online, offline, github, metric, manual)) == 1, _TRIGGER)
    require(("下载" not in text or download) and ("任务" not in text or task) and
            ("完成" not in text or download or task) and ("更新" not in text or github or file_event), _TRIGGER)
    if calendar:
        return calendar
    if manual:
        return {"kind": "manual"}
    if github:
        require("更新" in text, _TRIGGER)
        if not repo:
            questions.append(_REPO)
        warnings.append(_FETCH if "拉取" in text else
                        "仅监测公开仓库的分支更新。首次检查建立基准，不会拉取或执行远程代码。")
        return dict(kind="github", repo=repo, branch=branch)
    if metric:
        return _metric(text, questions)
    if task:
        ids = re.findall(r"(?<![0-9a-z])[0-9a-f]{32}(?![0-9a-z])", text, re.I)
        every = "任意主任务" in text
        require((len(ids) == 1 and not every) or (not ids and every),
                "请填写任务编号，或明确指定任意主任务完成后触发")
        return dict(kind="task", task=ids[0].lower() if ids else "")
    role = _device(_event_scopes(text)[0], questions)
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
    parts = re.split(r"(?<![一二三四五六日天1-7])到|(?<![a-z])to(?![a-z])", text)
    require(len(parts) <= 2 and "所有设备" not in text, _ROLE)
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


def _steps(text, trigger, paths, warnings, questions, plan=None):
    steps = []

    def add(action, name, role, params=None, needs=None):
        key = f"s{len(steps) + 1}"
        steps.append(dict(id=key, action=action, role=role, name=name, params=params or {}, needs=needs or []))
        return key

    def recipes(role, root, recipe, actions, previous=None, *, fetch=False):
        for action in actions:
            params = dict(root=root, recipe=recipe + "-" + action if recipe else "")
            if fetch:
                params["fetch"] = "github"
            name = "构建项目" if action == "build" else "测试项目"
            previous = [add(action, name, role, params, previous)]
        return previous

    if plan:
        previous = []
        if plan.transfer:
            previous = [add("sync", "单向同步项目", *plan.transfer)]
            warnings.append(_SYNC_ROOT)
        warnings.append(_APPROVAL)
        leaves = []
        for project in plan.projects:
            leaves.extend(recipes(project.role, project.root, project.recipe, project.actions, previous))
        if plan.notify:
            warnings.extend((_CHANNEL, _OUTCOME))
            add("notify", "通知工作流结果", "server", needs=leaves)
        return steps

    notify, health = "通知" in text, "检查" in text or "诊断" in text
    backup, sync = "备份" in text, "同步" in text
    build, test = "构建" in text, "测试" in text
    verify, restart, service = "校验" in text, "重启" in text, "Jarvis 服务" in text
    channel = "微信" in text or "钉钉" in text
    fetch = "拉取" in text
    require(not channel or notify, _UNSUPPORTED)
    require("文件" not in text or trigger["kind"] == "file" or verify or backup or sync, _UNSUPPORTED)
    require("项目" not in text or build or test or backup or sync or trigger["kind"] == "github", _UNSUPPORTED)
    require("仓库" not in text or trigger["kind"] == "github", _UNSUPPORTED)
    require(not re.search(r"(?i)\b[0-9a-f]{32}\b", text) or trigger["kind"] == "task", _UNSUPPORTED)
    require(not re.search(r"(?i)\b[0-9a-f]{64}\b|sha-?256|校验值|摘要|哈希", text) or verify, _UNSUPPORTED)
    require("原因" not in text or health, _UNSUPPORTED)
    require("所有设备" not in text or health and not service, _ROLE)
    require("自动选择" not in text or health and not service and not _roles(text) and "所有设备" not in text, _ROLE)
    require(not re.search("GPU|电量", text) or trigger["kind"] == "metric", _UNSUPPORTED)
    require(not re.search("python|cmake", text, re.I) or build or test, _UNSUPPORTED)
    require(not restart or (service and not health), _UNSUPPORTED)
    require("或" not in text and "克隆" not in text, _UNSUPPORTED)
    for clause in text.split("并")[1:]:
        require(re.search("通知|测试|构建|检查|校验|诊断", clause), _UNSUPPORTED)
    pipeline = re.findall("拉取|构建|测试", text)
    require(pipeline == [key for key in ("拉取", "构建", "测试") if key in text], _UNSUPPORTED)
    require(not fetch or trigger["kind"] == "github" and (build or test), _UNSUPPORTED)
    require(not re.search("通知 .*?并 .*?(检查|诊断|备份|同步|构建|测试|校验|重启)", text), _UNSUPPORTED)
    if service:
        health = None
    primary = sum(bool(t) for t in (backup, sync, build or test, verify, service, health))
    require(primary == 1 or (not primary and notify), _UNSUPPORTED)
    if backup or sync:
        role, params = _transfer(text, paths, questions)
        add("backup" if backup else "sync", "备份项目或文件" if backup else "单向同步文件", role, params)
        paths = []
    elif service:
        require((restart or "状态" in text or "检查" in text)
                and not (_roles(text) and set(_roles(text)) != {"server"}), _UNSUPPORTED)
        if restart:
            warnings.append("重启会中断 Jarvis 连接，仅适用于安装向导配置的服务器服务，需另行授权。")
        add("service", "重启 Jarvis 服务" if restart else "检查 Jarvis 服务", "server",
            dict(service="jarvis-server", operation="restart" if restart else "health"))
    elif health or build or test or verify:
        roles = list(dict.fromkeys(_roles(text)))
        if health and trigger["kind"] in ("device", "file"):
            roles = list(dict.fromkeys(_roles(_event_scopes(text)[1]))) or roles
        if health and "所有设备" in text:
            roles = list(_HEALTH)
        elif health and not roles and "自动选择" in text:
            roles = ["auto"]
        if not roles:
            questions.append(_ROLE)
            roles = [""]
        role = roles[0]
        require(health or len(roles) == 1, _ROLE)
        if health:
            for device in roles:
                add("health", _HEALTH.get(device, "检查设备运行情况"), device)
            if "原因" in text or "诊断" in text:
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
                questions.append("请填写运行设备上已有项目目录的绝对路径")
            choices = [key for key, expr in (("python", "python"), ("cmake", "cmake|ctest"))
                       if re.search(expr, text, re.I)]
            require(len(choices) <= 1, "请为构建和测试选择同一种项目类型")
            if not choices:
                questions.append("请选择 Python 或 CMake 对应的构建和测试方案")
            warnings.append(_APPROVAL)
            actions = [action for action, requested in (("build", build), ("test", test)) if requested]
            recipes(role, root, choices[0] if choices else "", actions, fetch=fetch)
    require(not paths, _PATH)
    if notify:
        warnings.append(_CHANNEL)
        if channel or health or build or test:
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
    text, paths = _arguments(text)
    plan = projects.parse(text, paths)
    if plan:
        text, paths, repo, branch = plan.trigger, [], "", ""
    else:
        text, repo, branch = _extract(text, paths)
    trigger = _trigger(text, offset, zone, paths, repo, branch, warnings, questions)
    if plan and questions:
        raise ValueError(questions[0])
    steps = _steps(text, trigger, paths, warnings, questions, plan)
    require(steps, _UNSUPPORTED)
    name = _title(trigger, steps)
    if plan:
        name = "同步后处理项目" if plan.transfer else "在 Windows 和 Mac 上并行处理项目"
    definition = dict(name=name, trigger=trigger, steps=steps)
    if not questions:
        definition = validate(definition)
    return dict(definition=definition, warnings=warnings, questions=questions)
