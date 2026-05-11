import argparse
import sys
from importlib.metadata import version

from .core import cmd_start, cmd_finish, cmd_list


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="forest")
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('forest')}")
    sub = parser.add_subparsers(dest="command")

    p_start = sub.add_parser("start", help="create an isolated working copy")
    p_start.add_argument("base_path", help="path to the base project")
    p_start.add_argument("name", help="kebab-case identifier (e.g. quick-silver-moon)")

    p_finish = sub.add_parser("finish", help="remove a working copy")
    p_finish.add_argument("name", help="kebab-case identifier of the worktree to remove")

    sub.add_parser("list", help="list active worktrees")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "start":
        result = cmd_start(args.base_path, args.name)
        print(result)
        return 0
    elif args.command == "finish":
        cmd_finish(args.name)
        return 0
    elif args.command == "list":
        for name in cmd_list():
            print(name)
        return 0
    else:
        parser.print_help()
        return 1
