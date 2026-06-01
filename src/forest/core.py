"""Core business logic for the forest CLI tool.

Provides functions to create, list, and remove git-worktree-backed working
copies used for parallel AI-assisted development.  Each worktree is created
via ``git worktree add`` and may include non-git-managed files (e.g.
``.env``, ``node_modules``) shared from the main project via the
``[start].share`` configuration in ``.forest.toml``.

Public API:
    - :func:`cmd_start`  -- create a new worktree and share files.
    - :func:`cmd_finish` -- remove a worktree and pull latest changes.
    - :func:`cmd_list`   -- list existing worktree names.
"""

import fnmatch
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from .config import SharePatterns, load_config

# Pattern matching kebab-case identifiers: lowercase alphanumeric segments
# joined by hyphens (e.g. "quick-silver-moon").
KEBAB_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

# Directories to skip when scanning for share candidates.
_SKIP_DIRS = frozenset({".worktrees", ".git"})


def _error(msg: str, code: int) -> None:
    """Print an error message to stderr and terminate the process.

    Args:
        msg: Human-readable error description.
        code: Exit status code returned to the shell.
    """
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def _resolve_base_path(base_path_str: str) -> Path:
    """Resolve and validate a base directory path.

    Expands ``~`` and makes the path absolute, then verifies the
    directory actually exists on disk.

    Args:
        base_path_str: Raw path string (may include ``~`` or relative
            segments).

    Returns:
        The fully resolved ``Path`` object.

    Raises:
        SystemExit: If the resolved path is not an existing directory.
    """
    p = Path(base_path_str).expanduser().resolve()
    if not p.is_dir():
        _error(f"path does not exist: {base_path_str}", 1)
    return p


def _validate_name(name: str) -> None:
    """Ensure *name* follows kebab-case conventions.

    Valid names contain only lowercase ASCII letters, digits, and hyphens,
    and must not start or end with a hyphen.

    Args:
        name: The worktree name to validate.

    Raises:
        SystemExit: If *name* does not match the kebab-case pattern.
    """
    if not KEBAB_RE.match(name):
        _error(f"name must be kebab-case (a-z, 0-9, hyphens): {name}", 2)


def _ensure_gitignore_entry(base_path: Path) -> None:
    """Ensure ``.worktrees/`` is listed in the project's ``.gitignore``.

    Appends ``.worktrees/`` to ``.gitignore`` if it doesn't already contain
    an entry for it.  Creates ``.gitignore`` if it doesn't exist.

    Args:
        base_path: Project root directory.
    """
    gitignore = base_path / ".gitignore"
    entry = ".worktrees/"

    if gitignore.is_file():
        content = gitignore.read_text()
        for line in content.splitlines():
            if line.strip() in (".worktrees", ".worktrees/"):
                return
        if not content.endswith("\n"):
            content += "\n"
        content += entry + "\n"
        gitignore.write_text(content)
    else:
        gitignore.write_text(entry + "\n")

    print(f"added '{entry}' to .gitignore", file=sys.stderr)


def _git_worktree_add(base_path: Path, worktree_path: Path, name: str) -> None:
    """Create a new git worktree with a new branch via ``git worktree add``.

    Atomically creates the worktree directory, a new branch from HEAD,
    checks out all git-tracked files, and registers the worktree.

    Args:
        base_path: The main project root directory.
        worktree_path: Target directory for the new worktree.
        name: Branch name and worktree identifier.

    Raises:
        SystemExit: If ``git worktree add`` fails (exit code 4).
    """
    result = subprocess.run(
        ["git", "worktree", "add", "-b", name, str(worktree_path), "HEAD"],
        capture_output=True,
        text=True,
        cwd=base_path,
    )
    if result.returncode != 0:
        _error(f"git worktree add failed: {result.stderr.strip()}", 4)


def _handle_rmtree_error(func, path, exc_info):
    """Handle removal errors from shutil.rmtree by retrying with elevated permissions.

    When a ``PermissionError`` occurs (e.g. read-only files), the handler
    adds write permission to the target and retries the failed operation.
    All other exceptions are re-raised unchanged.

    Args:
        func: The callable that failed (e.g. ``os.remove`` or ``os.rmdir``).
        path: Path to the file or directory that caused the error.
        exc_info: Triple of ``(type, value, traceback)`` from ``sys.exc_info()``.
    """
    if isinstance(exc_info[1], PermissionError):
        os.chmod(path, stat.S_IWUSR | stat.S_IRUSR)
        func(path)
    else:
        raise exc_info[1]


def _force_remove_worktree(worktree_path: Path, base_path: Path) -> None:
    """Force-remove a worktree directory and clean up git metadata.

    Falls back to shutil.rmtree when ``git worktree remove --force`` fails.
    Handles permission errors via chmod retry.  After physical removal,
    runs ``git worktree prune`` to clean stale metadata.

    Args:
        worktree_path: The worktree directory to remove.
        base_path: The main project root directory.

    Raises:
        SystemExit: If forced removal fails (exit code 11).
    """
    print(
        f"git worktree remove failed, force-removing {worktree_path}...",
        file=sys.stderr,
    )
    try:
        shutil.rmtree(worktree_path, onerror=_handle_rmtree_error)
    except OSError as e:
        _error(f"failed to force-remove worktree directory: {e}", 11)

    subprocess.run(
        ["git", "worktree", "prune"],
        capture_output=True,
        text=True,
        cwd=base_path,
    )


def _git_worktree_remove(base_path: Path, worktree_path: Path) -> None:
    """Remove a git worktree via ``git worktree remove``.

    Tries without ``--force`` first, then retries with ``--force`` to
    handle untracked files (e.g. files added via ``share``).  If both
    fail, falls back to :func:`_force_remove_worktree` (shutil.rmtree
    + git worktree prune).

    Args:
        base_path: The main project root directory.
        worktree_path: The worktree directory to remove.

    Raises:
        SystemExit: If all removal methods fail (exit code 11).
    """
    for force in (False, True):
        args = ["git", "worktree", "remove"]
        if force:
            args.append("--force")
        args.append(str(worktree_path))
        result = subprocess.run(
            args, capture_output=True, text=True, cwd=base_path
        )
        if result.returncode == 0:
            return
        if force:
            print(
                f"warning: git worktree remove --force failed: {result.stderr.strip()}",
                file=sys.stderr,
            )

    _force_remove_worktree(worktree_path, base_path)


def _collect_share_sources(base_path: Path, share: SharePatterns) -> list[Path]:
    """Collect paths matching share patterns from the base project.

    Scans the base project directory for files and directories that match
    the configured share patterns:

    - **Path patterns** (containing ``/``): resolved as relative paths
      from the project root.
    - **Basename patterns** (no ``/``): matched against names at every
      directory depth using :mod:`fnmatch`.

    Directories named ``.worktrees`` and ``.git`` are always skipped
    during the scan.  When a directory matches a basename pattern, it is
    not descended into further (its entire contents are included).

    Args:
        base_path: The main project root directory.
        share: Validated share patterns.

    Returns:
        A list of absolute ``Path`` objects to copy into the worktree.
    """
    sources: list[Path] = []

    # Path patterns: direct lookup from project root
    for pattern in share.path_patterns:
        target = base_path / pattern
        if target.exists():
            sources.append(target)
        else:
            print(
                f"  warning: share path not found, skipping: {pattern}",
                file=sys.stderr,
            )

    # Basename patterns: walk the directory tree
    if share.basename_patterns:
        for root, dirs, files in os.walk(base_path):
            # Skip .worktrees and .git
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]

            matched_dirs: set[str] = set()
            for pattern in share.basename_patterns:
                matches = fnmatch.filter(list(dirs) + files, pattern)
                for m in matches:
                    sources.append(Path(root) / m)
                    if m in dirs:
                        matched_dirs.add(m)

            # Don't descend into already-matched directories
            dirs[:] = [d for d in dirs if d not in matched_dirs]

    return sources


def _share_files(
    base_path: Path, worktree_path: Path, share: SharePatterns
) -> None:
    """Copy non-git-managed files matching share patterns into the worktree.

    Prefers ``rsync`` when available for faster, archive-mode copies.
    Falls back to :mod:`shutil` otherwise.  Share copy failures are
    treated as warnings and do not terminate the process.

    Args:
        base_path: The main project root directory.
        worktree_path: The worktree directory to copy into.
        share: Validated share patterns.
    """
    sources = _collect_share_sources(base_path, share)
    if not sources:
        return

    use_rsync = shutil.which("rsync") is not None

    for src in sources:
        rel = src.relative_to(base_path)
        dst = worktree_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        is_dir = src.is_dir()

        if use_rsync:
            src_arg = f"{src}/" if is_dir else str(src)
            dst_arg = f"{dst}/" if is_dir else str(dst)
            result = subprocess.run(
                ["rsync", "-a", src_arg, dst_arg],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                print(
                    f"  warning: share copy failed for {rel}: {result.stderr.strip()}",
                    file=sys.stderr,
                )
                continue
        else:
            try:
                if is_dir:
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                else:
                    shutil.copy2(src, dst)
            except OSError as e:
                print(
                    f"  warning: share copy failed for {rel}: {e}",
                    file=sys.stderr,
                )
                continue

        print(f"  shared: {rel}", file=sys.stderr)


def _has_unpushed_commits(worktree_path: Path) -> bool:
    """Check whether the worktree has commits not pushed to any remote.

    Args:
        worktree_path: The worktree directory to check.

    Returns:
        ``True`` if there are unpushed commits, ``False`` otherwise.
    """
    upstream = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "@{u}"],
        capture_output=True,
        text=True,
        cwd=worktree_path,
    )
    if upstream.returncode == 0:
        count = subprocess.run(
            ["git", "rev-list", "@{u}..HEAD", "--count"],
            capture_output=True,
            text=True,
            cwd=worktree_path,
        )
        return count.returncode == 0 and int(count.stdout.strip()) > 0

    remote_branches = subprocess.run(
        ["git", "branch", "-r", "--contains", "HEAD"],
        capture_output=True,
        text=True,
        cwd=worktree_path,
    )
    return not bool(remote_branches.stdout.strip())


def _resolve_branch_name(name: str, cwd: Path) -> str | None:
    """Resolve *name* to an actual branch name, allowing prefix matches.

    First checks for an exact match, then searches for branches ending
    with ``/<name>`` (e.g. ``feature/<name>``).

    Returns:
        The resolved branch name, or ``None`` if ambiguous or not found.
    """
    result = subprocess.run(
        ["git", "branch", "--format=%(refname:short)"],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    if result.returncode != 0:
        return name

    branches = [
        line.strip() for line in result.stdout.splitlines() if line.strip()
    ]

    if name in branches:
        return name

    suffix = "/" + name
    candidates = [b for b in branches if b.endswith(suffix)]

    if len(candidates) == 1:
        return candidates[0]

    if len(candidates) > 1:
        print(
            f"warning: multiple branches match '*{suffix}': "
            f"{', '.join(sorted(candidates))}, skipping deletion",
            file=sys.stderr,
        )

    return None


def _is_branch_merged(name: str, cwd: Path) -> bool:
    """Check whether branch *name* is merged into the current HEAD.

    Args:
        name: Branch name to check.
        cwd: Working directory where the git command is executed.

    Returns:
        ``True`` if the branch is fully merged into HEAD.
    """
    result = subprocess.run(
        ["git", "branch", "--merged", "HEAD"],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    if result.returncode != 0:
        return False
    merged = {
        line.strip().removeprefix("* ") for line in result.stdout.splitlines()
    }
    return name in merged


def _delete_branch(name: str, cwd: Path) -> None:
    """Delete a local git branch using ``git branch -d``.

    A status message is printed to stderr on both success and failure.
    Failures are treated as non-fatal warnings -- the function does not
    raise or exit the process.

    Args:
        name: Branch name to delete.
        cwd: Working directory where the git command is executed.
    """
    result = subprocess.run(
        ["git", "branch", "-d", name],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    if result.returncode == 0:
        print(f"deleted branch '{name}'", file=sys.stderr)
    else:
        print(
            f"warning: could not delete branch '{name}': {result.stderr.strip()}",
            file=sys.stderr,
        )


def _run_commands(commands: list[str], cwd: Path, error_code: int = 5) -> None:
    """Execute a sequence of shell commands sequentially.

    Each command is run via the shell (``shell=True``) in the specified
    working directory.  Execution stops at the first failure.

    Args:
        commands: List of shell command strings to execute.
        cwd: Working directory for command execution.
        error_code: Exit code to use when a command fails.

    Raises:
        SystemExit: If any command returns a non-zero exit code.
    """
    for cmd in commands:
        print(f"  running: {cmd}", file=sys.stderr)
        result = subprocess.run(cmd, shell=True, cwd=cwd)
        if result.returncode != 0:
            _error(
                f"command failed (exit {result.returncode}): {cmd}", error_code
            )


def cmd_start(base_path_str: str, name: str) -> str:
    """Create a new git worktree and share non-git-managed files.

    Creates a linked git worktree at ``.worktrees/<name>`` with a new
    branch from HEAD, then copies non-git-managed files matching the
    ``[start].share`` patterns into the worktree.

    Args:
        base_path_str: Path to the project root directory.
        name: Worktree identifier in kebab-case.

    Returns:
        The relative path to the newly created worktree
        (e.g. ``.worktrees/my-feature``).

    Raises:
        SystemExit: If the path is invalid, the name is malformed, a
            worktree with the same name already exists, or any start
            command fails.
    """
    base_path = _resolve_base_path(base_path_str)
    _validate_name(name)

    worktrees_dir = base_path / ".worktrees"
    worktree_path = worktrees_dir / name

    if worktree_path.exists():
        _error(f"worktree already exists: {name}", 3)

    config = load_config(base_path)

    print(f"creating git worktree .worktrees/{name}...", file=sys.stderr)
    _git_worktree_add(base_path, worktree_path, name)

    _ensure_gitignore_entry(worktree_path)

    toml_path = worktree_path / ".forest.toml"
    if not toml_path.exists():
        toml_path.write_text(
            "[start]\n"
            '# commands = ["npm install"]\n'
            '# share = [".env", "node_modules"]\n'
            "\n"
            "[finish]\n"
            '# commands = ["npm install"]\n'
        )
        print("created .forest.toml", file=sys.stderr)

    if config.start.share.patterns:
        print("sharing non-git files...", file=sys.stderr)
        _share_files(base_path, worktree_path, config.start.share)

    if config.start.commands:
        print("running start commands...", file=sys.stderr)
        _run_commands(config.start.commands, worktree_path, error_code=5)

    return f".worktrees/{name}"


def cmd_finish(name: str, *, no_pull: bool = False) -> None:
    """Remove a git worktree, pull latest changes, and delete merged branch.

    Removes the worktree at ``.worktrees/<name>``, runs ``git pull``
    on the current branch (unless *no_pull* is ``True``), deletes the local
    branch if it has been merged into HEAD, then runs any finish commands
    defined in the project configuration.

    Must be called from the project root directory.

    Args:
        name: Worktree identifier in kebab-case.
        no_pull: If ``True``, skip the automatic ``git pull``.

    Raises:
        SystemExit: If the current directory is not a project root, the
            worktree does not exist, ``git pull`` fails, or any finish
            command fails.
    """
    cwd = Path.cwd()
    _validate_name(name)

    worktrees_dir = cwd / ".worktrees"
    if not worktrees_dir.is_dir():
        _error("not in a project root (.worktrees/ not found)", 6)

    worktree_path = worktrees_dir / name

    if not worktree_path.is_dir():
        _error(f"worktree not found: {name}", 7)

    if not (worktree_path / ".git").exists():
        _error(f"directory exists but is not a valid worktree: {name}", 7)

    if _has_unpushed_commits(worktree_path):
        _error(
            f"unpushed commits found in '{name}'. Push your changes before finishing.",
            12,
        )

    print(f"removing .worktrees/{name}...", file=sys.stderr)
    _git_worktree_remove(cwd, worktree_path)

    if not no_pull:
        index_lock = cwd / ".git" / "index.lock"
        if index_lock.exists():
            print("removing stale .git/index.lock", file=sys.stderr)
            index_lock.unlink()

        print("running: git pull", file=sys.stderr)
        result = subprocess.run(
            ["git", "pull"], cwd=cwd, capture_output=True, text=True
        )
        if result.returncode != 0:
            _error(f"git pull failed: {result.stderr.strip()}", 10)

    resolved = _resolve_branch_name(name, cwd)
    if resolved is None:
        print(
            f"warning: branch '{name}' not found, skipping deletion",
            file=sys.stderr,
        )
    elif _is_branch_merged(resolved, cwd):
        _delete_branch(resolved, cwd)
    else:
        print(
            f"warning: branch '{resolved}' is not merged, skipping deletion",
            file=sys.stderr,
        )

    config = load_config(cwd)
    if config.finish.commands:
        print("running finish commands...", file=sys.stderr)
        _run_commands(config.finish.commands, cwd, error_code=8)


def cmd_list() -> list[str]:
    """List all existing worktree names under the current project.

    Scans the ``.worktrees/`` directory in the current working directory
    and returns sorted directory names.

    Returns:
        A sorted list of worktree names.  Returns an empty list if
        ``.worktrees/`` does not exist.
    """
    worktrees_dir = Path.cwd() / ".worktrees"
    if not worktrees_dir.is_dir():
        return []
    return sorted(
        entry.name for entry in worktrees_dir.iterdir() if entry.is_dir()
    )
