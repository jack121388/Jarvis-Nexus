"""Trusted catalog. Only the plugin worker calls run, with the approved values."""
from __future__ import annotations


SCOPE_NAMES = {
    "github.read": "向 api.github.com 查询公开仓库",
    "gitlab.read": "向 gitlab.com 查询公开项目",
    "file.read": "只读本次选择的文件",
    "xlsx.create": "仅在另存为时新建一个 Excel 工作簿，不覆盖已有文件",
    "volume.read": "查询所选卷的容量",
    "template.render": "本机文本处理",
}


class AdapterError(Exception):
    """Only static application messages cross the worker boundary."""


def _file(extensions):
    return dict(id="file", name="文件", kind="file", placeholder=extensions, filter=extensions)


def _entry(key, name, description, action, *, extensions="", repo="", extra=None):
    if repo:
        scope = key + ".read"
        field = dict(id="repo", name="公开仓库路径", kind="text", placeholder=repo, filter="")
    elif extensions:
        scope = "file.read"
        field = _file(extensions)
    else:
        scope = "volume.read"
        field = dict(id="directory", name="挂载目录", kind="directory", placeholder="", filter="")
    actions = [dict(id="inspect", name=action, fields=[field], scopes=[scope])]
    if extra:
        actions.append(dict(extra, scopes=[scope]))
    return dict(id=key, version="1.0.0", name=name, description=description, scopes=[scope], actions=actions)


def _office():
    item = _entry("office", "Microsoft Office",
                  "统计 Office 文档结构（512 MiB），或将 UTF-8 CSV、TSV（2 MiB）另存为 Excel 工作簿。所有单元格均按文本写入，保留前导零，不执行公式或宏。",
                  "检查文档结构", extensions=".docx .xlsx .pptx .docm .xlsm .pptm")
    item["version"] = "1.1.0"
    item["scopes"].append("xlsx.create")
    item["actions"].append(dict(id="workbook", name="将 CSV 或 TSV 另存为 Excel 工作簿",
                                fields=[_file(".csv .tsv")], scopes=list(item["scopes"]), save=".xlsx"))
    return item


def catalog() -> list[dict]:
    """Return fresh manifests so caller edits cannot alter the worker's schema."""
    return [
        _entry("github", "GitHub", "匿名查询公开仓库的默认分支、热度和更新时间。请勿输入令牌。",
               "查询公开仓库", repo="octocat/Hello-World"),
        _entry("gitlab", "GitLab", "匿名查询 GitLab.com 公开项目，支持子组路径。请勿输入令牌。",
               "查询公开仓库", repo="group/subgroup/project"),
        _entry("blender", "Blender", "统计未压缩的 Blender 2–4 项目中的场景、对象和素材。上限 16 GiB，不运行脚本。",
               "统计场景资源", extensions=".blend"),
        _entry("photoshop", "Photoshop", "读取 PSD 或 PSB 画布尺寸、色彩模式、通道和主图层记录数。上限 16 GiB。",
               "检查画布", extensions=".psd .psb"),
        _entry("unreal", "Unreal Engine", "读取 .uproject 中的引擎版本、模块和插件配置。上限 1 MiB。",
               "检查项目配置", extensions=".uproject"),
        _entry("unity", "Unity", "选择 Packages/manifest.json 检查直接依赖，或选择 ProjectSettings/ProjectVersion.txt 查看编辑器版本。上限 1 MiB。",
               "检查项目配置", extensions=".json .txt"),
        _office(),
        _entry("chrome", "Google Chrome", "检查扩展 manifest.json 的权限（1 MiB），或统计导出书签中的重复网址（4 MiB）。不加载扩展或访问网页。",
               "检查扩展权限", extensions=".json",
               extra=dict(id="bookmarks", name="统计重复书签", fields=[_file(".html .htm")])),
        _entry("nas", "NAS", "查询已挂载共享卷的可用空间，或估算传输后的余量。Windows 按映射盘符统计，不传输文件。",
               "查询可用空间", extra=dict(id="plan", name="估算传输后剩余空间", fields=[
                   dict(id="directory", name="挂载目录", kind="directory", placeholder="", filter=""),
                   dict(id="gib", name="计划传输量（GiB）", kind="text", placeholder="1.5", filter="")])),
        _entry("home", "Home Assistant", "读取 /api/states 导出的 JSON 快照，统计不可用和低电量实体。上限 4 MiB，不连接或控制设备。",
               "检查智能家居快照", extensions=".json"),
    ]


def run(plugin_id: str, action_id: str, values: dict[str, str]) -> str | tuple[str, bytes]:
    entry = next((row for row in catalog() if row["id"] == plugin_id), None)
    action = entry and next((a for a in entry["actions"] if a["id"] == action_id), None)
    if not action or type(values) is not dict:
        raise AdapterError("无效的请求参数")
    if ({field["id"] for field in action["fields"]} != values.keys()
            or any(type(v) is not str or not 1 <= len(v) <= 4096 for v in values.values())):
        raise AdapterError("请核对输入")
    if plugin_id in ("github", "gitlab"):
        from .integrations_repos import repository
        result = repository(plugin_id, values["repo"])
    else:
        from .integrations import read_local
        result = read_local(plugin_id, action, values)
    if action.get("save"):
        summary, data = result
        return _lines(summary), data
    return _lines(result)


def _lines(result):
    return "\n".join(f"{label} · {item}" for label, item in result.items())


def format_result(result: str, tr) -> str:
    """Translate the fixed labels, preserving the values as plain text."""
    rows = []
    for line in result.splitlines():
        key, sep, value = line.partition(" · ")
        rows.append(tr(key) + sep + value if sep else line)
    return "\n".join(rows)
