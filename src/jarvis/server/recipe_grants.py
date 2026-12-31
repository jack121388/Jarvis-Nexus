"""Interactive Linux-only administration of this server's recipe grants."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from ..resources import protocol
from ..resources._recipe_sources import RECIPES


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, "参数无效，请查看 --help。\n")


def _parse():
    parser = _Parser(prog="python3 -m jarvis.server.recipe_grants", allow_abbrev=False,
                     description="在本机查看、批准或撤销 Jarvis 服务器的构建和测试权限。")
    parser.add_argument("--config", type=Path, default=Path.home() / ".config/jarvis/server.json",
                        help="服务器登记文件")
    parser.add_argument("--root", type=Path, default=Path.home() / ".local/share/jarvis",
                        help="正在使用的 Jarvis 数据目录")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("list", help="列出本机权限和可用的构建工具")
    approve = modes.add_parser("approve", help="核对并批准此项目当前的源码")
    approve.add_argument("recipe", choices=RECIPES)
    approve.add_argument("project", type=Path)
    revoke = modes.add_parser("revoke", help="按权限编号撤销")
    revoke.add_argument("id")
    return parser.parse_args()


def _manage(service, args):
    if args.mode == "list":
        state = service.local_state()
        print("可用操作", " ".join(state["available"]) or "无")
        for row in state["items"]:
            print(row["id"], row["recipe"], row["digest"], row["root"])
        return 0
    if args.mode == "revoke":
        service.revoke_local(args.id)
        print("已撤销。")
        return 0
    proposal = service.inspect_local(str(args.project.absolute()), args.recipe)
    print("仅批准可完全信任、已审核的项目。测试与构建脚本可使用当前账户权限和网络。")
    print("工作流可以重复运行此版本。使用临时副本，运行结束后删除产物。")
    print(proposal.recipe, proposal.root)
    for tool, _ in proposal.tools:
        print(tool)
    print("纳入文件", len(proposal.files), "已排除的条目", proposal.omitted)
    for name in proposal.files:
        print("  " + name)
    print("SHA-256", proposal.digest)
    if input("输入摘要的前 12 位确认批准，按回车取消。").strip() != proposal.digest[:12]:
        print("已取消。")
        return 1
    print("权限编号", service.approve_local(proposal))
    return 0


def main(service_type):
    args = _parse()
    if (sys.platform != "linux" or os.geteuid() == 0
            or not sys.stdin.isatty() or not sys.stdout.isatty()):
        print("请使用运行服务的普通账户，在 Linux 服务器终端操作。", file=sys.stderr)
        return 1
    from . import setup

    os.umask(0o077)
    try:
        config = args.config.absolute()
        data = setup.checked(json.loads(setup.read_config(config)))
        owner = protocol.binding(data["server"])
        service = service_type(args.root.absolute() / "resources/recipes", "server")
        service.set_identity(lambda role: owner if role == "server" else "")
        service.set_enabled(True)
        try:
            return _manage(service, args)
        finally:
            service.close()
    except (KeyboardInterrupt, EOFError):
        print("\n已取消。")
    except protocol.ResourceError as exc:
        print("操作未完成。请检查项目源码、工具、权限和登记状态。", exc.code, file=sys.stderr)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, RecursionError):
        print("无法读取本机项目、服务器登记文件或数据目录。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    from ..resources.recipes import Service

    raise SystemExit(main(Service))
