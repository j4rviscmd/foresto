"""Core business logic for the forest CLI tool.

Provides functions to create, list, and remove git-worktree-backed working
copies used for parallel AI-assisted development.  Each worktree is a full
directory copy (excluding ``.worktrees/`` and user-configured patterns)
registered as a real git worktree so that standard git tooling
(e.g. ``git worktree list``, ``lazygit``) can discover and interact with it.

Public API:
    - :func:`cmd_start`  -- create a new worktree copy and branch.
    - :func:`cmd_finish` -- remove a worktree and pull latest changes.
    - :func:`cmd_list`   -- list existing worktree names.
"""

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .config import ExcludePatterns, load_config

# Pattern matching kebab-case identifiers: lowercase alphanumeric segments
# joined by hyphens (e.g. "quick-silver-moon").
KEBAB_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

# Maximum retries for rmtree on macOS where Spotlight/Finder can race.
_RMTREE_MAX_RETRIES = 3
_RMTREE_RETRY_DELAY = 0.5  # seconds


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


def _clean_gitignore(base_path: Path) -> None:
    """Remove ``.worktrees`` entries from a ``.gitignore`` file.

    Reads the ``.gitignore`` file at *base_path*, removes any lines whose
    stripped content is exactly ``.worktrees`` or ``.worktrees/``, and
    writes the file back only if lines were actually removed.

    Args:
        base_path: Directory containing the ``.gitignore`` to clean.
    """
    gitignore = base_path / ".gitignore"
    if not gitignore.is_file():
        return

    original = gitignore.read_text()
    lines = original.splitlines(True)
    cleaned = [
        line for line in lines if line.strip() not in (".worktrees", ".worktrees/")
    ]

    if cleaned != lines:
        gitignore.write_text("".join(cleaned))
        print("cleaned .worktrees entry from .gitignore", file=sys.stderr)


def _robust_rmtree(path: Path) -> bool:
    """Delete a directory tree, falling back to an OS-specific force remove.

    Tries :func:`shutil.rmtree` first with retries (to handle transient
    macOS race conditions from Spotlight/Finder).  If the directory still
    exists, falls back to ``rd /s /q`` on Windows or ``rm -rf`` on Unix.
    Also handles files and symlinks.

    Args:
        path: Directory, file, or symlink to remove.

    Returns:
        ``True`` if *path* no longer exists, ``False`` if it could not
        be removed.
    """
    if path.is_symlink():
        try:
            path.unlink()
            return True
        except OSError:
            return False
    if not path.exists():
        return True

    # Symlinks and regular files can both be unlinked directly.
    if path.is_file():
        try:
            path.unlink()
            return True
        except OSError:
            return False

    # Retry shutil.rmtree to handle transient macOS race conditions
    # (e.g. Spotlight indexing, .DS_Store generation).
    for attempt in range(_RMTREE_MAX_RETRIES):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return True
        if attempt < _RMTREE_MAX_RETRIES - 1:
            time.sleep(_RMTREE_RETRY_DELAY)

    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "rd", "/s", "/q", str(path)],
            capture_output=True,
        )
        if result.returncode != 0 and path.exists():
            print(
                f"warning: force-remove failed: {result.stderr.decode().strip()}",
                file=sys.stderr,
            )
    else:
        subprocess.run(
            ["rm", "-rf", "--", str(path)],
            capture_output=True,
        )

    return not path.exists()


# Directory name that is always excluded from worktree copies.
_ALWAYS_EXCLUDE = frozenset({".worktrees"})


def _copy_tree(src: Path, dst: Path, exclude: ExcludePatterns | None = None) -> None:
    """Recursively copy a directory tree, excluding configured patterns.

    ``.worktrees`` is always excluded regardless of configuration.
    Prefers ``rsync`` when available for faster, archive-mode copies.
    Falls back to :func:`shutil.copytree` with an ignore callback.

    Supports two types of exclusion patterns:

    - **Basename patterns** (no ``/``): exclude matching names at any depth.
      Passed to rsync as ``--exclude=<pattern>`` and to shutil via
      :func:`fnmatch.filter`.
    - **Path patterns** (contains ``/``): exclude specific paths relative
      to the project root.  Passed to rsync as ``--exclude=<pattern>`` and
      matched via relative-path comparison in the shutil fallback.

    Args:
        src: Source directory path.
        dst: Destination directory path (must not exist yet for
            ``shutil.copytree``).
        exclude: User-configured exclusion patterns.

    Raises:
        SystemExit: If the copy operation fails.
    """
    basename_patterns = list(_ALWAYS_EXCLUDE)
    path_patterns: list[str] = []
    if exclude is not None:
        basename_patterns.extend(
            p for p in exclude.basename_patterns if p not in _ALWAYS_EXCLUDE
        )
        path_patterns = exclude.path_patterns

    if shutil.which("rsync"):
        # rsync natively supports both basename and path-based exclude patterns:
        # - patterns without '/' match at any depth
        # - patterns with '/' are matched against the transfer-relative path
        args = [
            "rsync",
            "-a",
            *(f"--exclude={p}" for p in basename_patterns),
            *(f"--exclude={p}" for p in path_patterns),
            f"{src}/",
            f"{dst}/",
        ]
        result = subprocess.run(args, capture_output=True, text=True)
        if result.returncode != 0:
            _error(f"copy failed: {result.stderr.strip()}", 4)
    else:
        from fnmatch import filter as fnfilter

        path_set = frozenset(path_patterns)

        def _ignore_fn(directory: str, contents: list[str]) -> set[str]:
            ignored: set[str] = set()

            # Basename matching (same as shutil.ignore_patterns)
            for pattern in basename_patterns:
                ignored.update(fnfilter(contents, pattern))

            # Path matching (relative to src root)
            if path_set:
                dir_path = Path(directory)
                rel_dir = dir_path.relative_to(src)
                for name in contents:
                    rel_path = (rel_dir / name).as_posix()
                    if rel_path in path_set:
                        ignored.add(name)

            return ignored

        try:
            shutil.copytree(src, dst, ignore=_ignore_fn)
        except OSError as e:
            _error(f"copy failed: {e}", 4)


def _register_worktree(base_path: Path, worktree_path: Path, name: str) -> None:
    """Register a copied worktree directory as a real git worktree.

    Reads HEAD from the worktree's copied ``.git/`` directory, deletes the
    directory, then creates a ``.git`` *file* (not directory) pointing to
    the main repo's worktree registration and writes the registration files
    under ``<main>/.git/worktrees/<name>/``.

    Args:
        base_path: The main project root directory.
        worktree_path: The copied worktree directory.
        name: Worktree identifier (also used as the registration name).

    Raises:
        SystemExit: If the registration fails (exit code 11).
    """
    git_dir = worktree_path / ".git"

    if not git_dir.is_dir():
        _error("no .git directory found in worktree copy", 11)

    wt_reg = base_path / ".git" / "worktrees" / name
    if wt_reg.exists():
        _error(f"git worktree registration already exists: {name}", 11)

    head_content = (git_dir / "HEAD").read_text().strip()
    if not _robust_rmtree(git_dir):
        _error("failed to remove .git directory from worktree copy", 11)

    try:
        wt_reg.mkdir(parents=True)
        (wt_reg / "locked").write_text("initializing\n")
        (wt_reg / "HEAD").write_text(f"{head_content}\n")
        (wt_reg / "commondir").write_text("../..\n")
        (wt_reg / "gitdir").write_text(f"{worktree_path}/.git\n")

        git_dir.write_text(f"gitdir: {wt_reg}\n")

        (wt_reg / "locked").unlink()
    except OSError as e:
        if wt_reg.is_dir() and not _robust_rmtree(wt_reg):
            print(f"warning: could not clean up {wt_reg}", file=sys.stderr)
        if not _robust_rmtree(worktree_path):
            print(f"warning: could not clean up {worktree_path}", file=sys.stderr)
        _error(f"worktree registration failed: {e}", 11)

    print(f"registered git worktree {name}", file=sys.stderr)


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


def _sync_index(cwd: Path) -> None:
    """Populate the git index from HEAD after manual worktree registration.

    When a worktree is registered manually (without ``git worktree add``),
    no index file is created.  This leaves git with an empty index, causing
    every tracked file to appear as both deleted and untracked.

    Running ``git read-tree HEAD`` writes the tree object referenced by HEAD
    into the index without touching the working directory.

    Args:
        cwd: The worktree directory where the index should be populated.

    Raises:
        SystemExit: If ``git read-tree`` returns a non-zero exit code.
    """
    result = subprocess.run(
        ["git", "read-tree", "HEAD"],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    if result.returncode != 0:
        _error(f"index sync failed: {result.stderr.strip()}", 14)


def _create_branch(name: str, cwd: Path) -> None:
    """Create and checkout a new git branch in the given working directory.

    Args:
        name: Branch name (typically the worktree name).
        cwd: Working directory where the git command is executed.

    Raises:
        SystemExit: If ``git checkout -b`` returns a non-zero exit code.
    """
    result = subprocess.run(
        ["git", "checkout", "-b", name],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    if result.returncode != 0:
        _error(f"branch creation failed: {result.stderr.strip()}", 9)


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
    merged = {line.strip().removeprefix("* ") for line in result.stdout.splitlines()}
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
            _error(f"command failed (exit {result.returncode}): {cmd}", error_code)


def cmd_start(base_path_str: str, name: str) -> str:
    """Create a new worktree copy and initialise a git branch.

    Copies the entire project (excluding ``.worktrees/``) into a new
    directory under ``.worktrees/<name>``, creates and checks out a git
    branch named *name*, and optionally runs start commands defined in
    the project configuration.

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

    worktrees_dir.mkdir(exist_ok=True)

    config = load_config(base_path)

    print(f"copying to .worktrees/{name}...", file=sys.stderr)
    _copy_tree(base_path, worktree_path, exclude=config.start.exclude)
    _clean_gitignore(worktree_path)

    # Ensure .worktrees/ exists inside the copy so git can track it;
    # .gitkeep prevents the empty directory from being ignored.
    (worktree_path / ".worktrees").mkdir(exist_ok=True)
    (worktree_path / ".worktrees" / ".gitkeep").touch()

    print(f"registering git worktree {name}...", file=sys.stderr)
    _register_worktree(base_path, worktree_path, name)

    print("syncing git index...", file=sys.stderr)
    _sync_index(worktree_path)

    print(f"creating branch {name}...", file=sys.stderr)
    _create_branch(name, worktree_path)

    if config.start.commands:
        print("running start commands...", file=sys.stderr)
        _run_commands(config.start.commands, worktree_path, error_code=5)

    return f".worktrees/{name}"


def cmd_finish(name: str, *, no_pull: bool = False) -> None:
    """Remove an existing worktree, pull latest changes, delete merged branch, and optionally run finish commands.

    Deletes the worktree directory at ``.worktrees/<name>``, runs ``git pull``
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

    if (worktree_path / ".git").is_file() and _has_unpushed_commits(worktree_path):
        _error(
            f"unpushed commits found in '{name}'. Push your changes before finishing.",
            12,
        )

    print(f"removing .worktrees/{name}...", file=sys.stderr)

    wt_reg = cwd / ".git" / "worktrees" / name
    if wt_reg.is_dir() and not _robust_rmtree(wt_reg):
        print(f"warning: could not remove {wt_reg}", file=sys.stderr)

    if not _robust_rmtree(worktree_path):
        print(f"warning: could not remove {worktree_path}", file=sys.stderr)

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

    if _is_branch_merged(name, cwd):
        _delete_branch(name, cwd)
    else:
        print(
            f"warning: branch '{name}' is not merged, skipping deletion",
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
    return sorted(entry.name for entry in worktrees_dir.iterdir() if entry.is_dir())
