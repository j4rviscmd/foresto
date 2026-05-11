import re
import shutil
import subprocess
import sys
from pathlib import Path

from .config import load_config

KEBAB_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def _error(msg: str, code: int) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def _resolve_base_path(base_path_str: str) -> Path:
    p = Path(base_path_str).expanduser().resolve()
    if not p.is_dir():
        _error(f"path does not exist: {base_path_str}", 1)
    return p


def _validate_name(name: str) -> None:
    if not KEBAB_RE.match(name):
        _error(f"name must be kebab-case (a-z, 0-9, hyphens): {name}", 2)


def _generate_worktree_name(base_path: Path, name: str) -> str:
    return f"{base_path.name}_{name}"


def _ensure_gitignore(base_path: Path) -> None:
    gitignore = base_path / ".gitignore"
    entry = ".worktrees/"
    if gitignore.is_file():
        content = gitignore.read_text()
        for line in content.splitlines():
            if line.strip() == entry:
                return
        if not content.endswith("\n"):
            content += "\n"
        content += entry + "\n"
        gitignore.write_text(content)
    else:
        gitignore.write_text(entry + "\n")


def _copy_tree(src: Path, dst: Path) -> None:
    if shutil.which("rsync"):
        result = subprocess.run(
            ["rsync", "-a", "--exclude=.worktrees", f"{src}/", f"{dst}/"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            _error(f"copy failed: {result.stderr.strip()}", 4)
    else:
        def _ignore(directory, contents):
            if ".worktrees" in contents:
                return [".worktrees"]
            return []

        try:
            shutil.copytree(src, dst, ignore=_ignore)
        except OSError as e:
            _error(f"copy failed: {e}", 4)


def _create_branch(name: str, cwd: Path) -> None:
    result = subprocess.run(
        ["git", "checkout", "-b", name],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    if result.returncode != 0:
        _error(f"branch creation failed: {result.stderr.strip()}", 9)


def _run_commands(commands: list[str], cwd: Path, error_code: int = 5) -> None:
    for cmd in commands:
        print(f"  running: {cmd}", file=sys.stderr)
        result = subprocess.run(cmd, shell=True, cwd=cwd)
        if result.returncode != 0:
            _error(f"command failed (exit {result.returncode}): {cmd}", error_code)


def cmd_start(base_path_str: str, name: str) -> str:
    base_path = _resolve_base_path(base_path_str)
    _validate_name(name)

    worktree_name = _generate_worktree_name(base_path, name)
    worktrees_dir = base_path / ".worktrees"
    worktree_path = worktrees_dir / worktree_name

    if worktree_path.exists():
        _error(f"worktree already exists: {worktree_name}", 3)

    worktrees_dir.mkdir(exist_ok=True)
    _ensure_gitignore(base_path)

    print(f"copying to .worktrees/{worktree_name}...", file=sys.stderr)
    _copy_tree(base_path, worktree_path)

    print(f"creating branch {name}...", file=sys.stderr)
    _create_branch(name, worktree_path)

    config = load_config(base_path)
    if config.start.commands:
        print("running start commands...", file=sys.stderr)
        _run_commands(config.start.commands, worktree_path, error_code=5)

    return f".worktrees/{worktree_name}"


def cmd_finish(name: str) -> None:
    cwd = Path.cwd()
    _validate_name(name)

    worktrees_dir = cwd / ".worktrees"
    if not worktrees_dir.is_dir():
        _error("not in a project root (.worktrees/ not found)", 6)

    worktree_name = _generate_worktree_name(cwd, name)
    worktree_path = worktrees_dir / worktree_name

    if not worktree_path.is_dir():
        _error(f"worktree not found: {worktree_name}", 7)

    print(f"removing .worktrees/{worktree_name}...", file=sys.stderr)
    shutil.rmtree(worktree_path)

    config = load_config(cwd)
    if config.finish.commands:
        print("running finish commands...", file=sys.stderr)
        _run_commands(config.finish.commands, cwd, error_code=8)


def cmd_list() -> list[str]:
    worktrees_dir = Path.cwd() / ".worktrees"
    if not worktrees_dir.is_dir():
        return []
    return sorted(
        entry.name for entry in worktrees_dir.iterdir() if entry.is_dir()
    )
