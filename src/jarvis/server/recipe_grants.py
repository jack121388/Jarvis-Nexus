"""Interactive Linux-only administration of this server's recipe grants."""
from __future__ import annotations

import argparse
from datetime import datetime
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
    approve = modes.add_parser("approve", allow_abbrev=False, help="核对并批准此项目当前的源码")
    approve.add_argument("recipe", choices=RECIPES)
    approve.add_argument("project", type=Path)
    review = modes.add_parser("review-source", allow_abbrev=False,
                              help="检查并批准等待服务器授权的 GitHub 提交，不覆盖项目目录")
    review.add_argument("run")
    review.add_argument("step")
    for command in (approve, review):
        command.add_argument("--retain-artifacts", action="store_true",
                             help="允许已登记的服务器读取本机保留的成果，最多可读取 7 天")
    revoke = modes.add_parser("revoke", help="按权限编号撤销")
    revoke.add_argument("id")
    clear = modes.add_parser("clear-artifacts", help="清理指定权限保留的全部成果，保留授权和运行回执")
    clear.add_argument("id")
    return parser.parse_args()


def _manage(service, args):
    if args.mode == "review-source":
        from ._source_terminal import review_source

        return review_source(service, args, _explain)
    if args.mode == "list":
        state = service.local_state(retention=True)
        print("可用操作", " ".join(state["available"]) or "无")
        for row in state["items"]:
            print(row["id"], row["recipe"], row["digest"], row["root"])
            if "source" in row:
                source = row["source"]
                print("  GitHub", source["repo"], source["branch"] or "默认分支", source["commit"])
                print("  来源标识", source["origin"], "私有副本", source["bytes"], "字节")
            usage = row["retention"]
            if usage["groups"]:
                when = datetime.fromtimestamp(usage["expires"]).strftime("%Y-%m-%d %H:%M")
                print("  已保留", usage["groups"], "组，", usage["bytes"], "字节，最早到期时间", when)
            else:
                print("  已开启成果保留，暂无成果。" if usage["enabled"] else "  仅记录检查结果和数量。")
        return 0
    if args.mode == "clear-artifacts":
        count = service.clear_local(args.id)
        print("已清理", count, "组本机成果。授权和运行回执保持不变。")
        return 0
    if args.mode == "revoke":
        service.revoke_local(args.id)
        print("已撤销并清除此授权保留的本机成果。已下载的副本不受影响。")
        return 0
    proposal = service.inspect_local(str(args.project.absolute()), args.recipe)
    _explain(proposal.recipe, proposal.previous, args.retain_artifacts)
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
    print("权限编号", service.approve_local(proposal, retain=args.retain_artifacts))
    return 0


def _explain(recipe, previous, retain):
    print("仅批准可完全信任、已审核的项目。测试与构建脚本可使用当前账户权限和网络。")
    print("工作流可以重复运行此版本。运行结束后删除工作副本。")
    if retain:
        print("允许已登记的服务器读取保留的成果。")
        print("仅保留已验证的 CMake 二进制文件。" if recipe == "cmake-build"
              else "仅保留编译检查或测试汇总报告，不含源码和日志。")
        print("每次最多 32 项、128 MiB。7 天后不可读取，访问时清理过期数据。本机超过 64 组或 512 MiB 时会提前清理最早的成果。")
    else:
        print("仅记录检查结果和数量。批准时加 --retain-artifacts 可保留成果。")
    if previous:
        print("重新批准会清除上次授权保留的成果。已下载的副本不受影响。")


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
        data = setup.checked(json.loads(setup.read_config(config), object_pairs_hook=setup._unique))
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
