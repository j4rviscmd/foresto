import argparse
from importlib.metadata import version

from .core import cmd_finish, cmd_list, cmd_start


def build_parser() -> argparse.ArgumentParser:
    """Build and return the CLI argument parser for ``foresto``.

    Defines three subcommands:

    - ``start`` -- create an isolated working copy.
    - ``finish`` -- remove a working copy and pull latest changes.
    - ``list`` -- list active worktrees.

    Returns:
        The configured :class:`argparse.ArgumentParser` instance.
    """
    parser = argparse.ArgumentParser(prog="foresto")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('foresto')}"
    )
    sub = parser.add_subparsers(dest="command")

    p_start = sub.add_parser("start", help="create an isolated working copy")
    p_start.add_argument("base_path", help="path to the base project")
    p_start.add_argument("name", help="kebab-case identifier (e.g. quick-silver-moon)")

    p_finish = sub.add_parser("finish", help="remove a working copy")
    p_finish.add_argument(
        "name", help="kebab-case identifier of the worktree to remove"
    )
    p_finish.add_argument(
        "--no-pull", action="store_true", help="skip automatic git pull"
    )

    sub.add_parser("list", help="list active worktrees")

    return parser


def main() -> int:
    """Entry point for the ``foresto`` CLI.

    Parses command-line arguments and dispatches to the appropriate
    :mod:`core` command function.  Prints help text and returns ``1``
    when no subcommand is provided.

    Returns:
        Exit code -- ``0`` on success, ``1`` when no subcommand is given.
    """
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "start":
        result = cmd_start(args.base_path, args.name)
        print(result)
        return 0
    elif args.command == "finish":
        cmd_finish(args.name, no_pull=args.no_pull)
        return 0
    elif args.command == "list":
        for name in cmd_list():
            print(name)
        return 0
    else:
        parser.print_help()
        return 1
