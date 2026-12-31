"""UI labels shared by resource pages. Wire errors never contain server output."""
from ..i18n import tr


def choice_size(combo, size):
    """Leave room for icons and the native macOS arrow beside the longest label."""
    metrics = combo.fontMetrics()
    width = max((metrics.horizontalAdvance(combo.itemText(i)) for i in range(combo.count())), default=0)
    if any(not combo.itemIcon(i).isNull() for i in range(combo.count())):
        width += combo.iconSize().width() + 6
    size.setWidth(min(combo.maximumWidth(), max(size.width(), 126, width + 48)))
    return size


def role_name(role):
    if role == "server":
        return tr("服务器")
    return {"windows": "Windows", "mac": "Mac"}.get(role, tr("设备"))


_ERRORS = {
    "denied": "设备未授权或已关闭共享",
    "unauthorized": "设备未授权或已关闭共享",
    "access": "没有访问权限",
    "busy": "设备正忙，请稍后重试",
    "invalid": "请求无效",
    "offline": "设备离线，连接后重试",
    "changed": "内容或设备已更改，请刷新后重试",
    "cancelled": "已取消",
    "canceled": "已取消",
    "exists": "已存在同名文件",
    "not_found": "找不到文件或目录",
    "unsupported": "当前设备不支持此操作",
    "unavailable": "服务暂时不可用",
    "too_large": "文件过大",
    "timeout": "连接超时",
    "uncertain": "连接中断，请先核实操作结果",
    "checksum": "文件校验失败",
    "storage": "存储空间不足",
    "no_space": "存储空间不足",
    "protocol": "设备版本不兼容",
    "io": "无法读写文件或连接设备",
}


def error_text(code):
    return tr(_ERRORS.get(code, "操作失败，请重试"))
