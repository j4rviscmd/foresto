"""Core business logic for the foresto CLI tool.

Provides functions to create, list, and remove git-worktree-backed working
copies used for parallel AI-assisted development.  Each worktree is created
via ``git worktree add`` and may include non-git-managed files (e.g.
``.env``, ``node_modules``) shared from the main project via the
``[start].share`` configuration in ``.foresto.toml``.

Public API:
    - :func:`cmd_start`  -- create a new worktree and share files.
    - :func:`cmd_finish` -- remove a worktree and pull latest changes.
    - :func:`cmd_list`   -- list existing worktree names.
"""

import fnmatch
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

# Optional dependency used to detect processes locking a worktree on Windows.
# Imported defensively so the CLI still works (without lock detection) if the
# package is unavailable -- core commands must not hard-fail on import.
try:
    import psutil
except ImportError:  # pragma: no cover - exercised only when psutil is absent
    psutil = None  # type: ignore[assignment]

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
        # Why: .gitignoreは非ASCII UTF-8(コメント内のem-dash等)を含むことがあるが、Windowsでは
        # 暗黙codecがロケール既定(日本語環境はcp932)になり、デコードがUnicodeDecodeErrorを
        # 投げて`foresto start`がクラッシュした(issue #27)
        content = gitignore.read_text(encoding="utf-8")
        for line in content.splitlines():
            if line.strip() in (".worktrees", ".worktrees/"):
                return
        if not content.endswith("\n"):
            content += "\n"
        content += entry + "\n"
        # Why: 書き込みもUTF-8固定。ロケール既定のままだとcp932へ暗黙再エンコードされ、
        # gitがUTF-8として扱うバイト列が壊れる(issue #27)
        gitignore.write_text(content, encoding="utf-8")
    else:
        gitignore.write_text(entry + "\n", encoding="utf-8")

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
        check=False,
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


def _find_processes_locking_path(path: Path) -> list:
    """Find processes whose current working directory is under *path*.

    Used on Windows to detect processes (e.g. a terminal shell opened to the
    worktree) that hold an OS-level lock preventing directory removal.  Only
    the *current working directory* is checked -- intentionally NOT open file
    handles, so that editors (e.g. Code.exe) merely having files open under the
    worktree are not offered for termination.

    Returns an empty list when psutil is unavailable or *path* does not exist.

    Args:
        path: The directory path to check for locks.

    Returns:
        A list of psutil.Process objects whose cwd is *path* or beneath it.
    """
    if psutil is None or not path.exists():
        return []

    # Normalize without a trailing separator, then require an exact match or a
    # separator boundary so ".worktrees/test-wt" does NOT match a sibling
    # worktree such as ".worktrees/test-wt-other".
    target = str(path).rstrip("\\/").lower()

    locking_processes: list = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            cwd = proc.cwd()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        if not cwd:
            continue
        norm = str(cwd).rstrip("\\/").lower()
        if norm == target or norm.startswith((target + "\\", target + "/")):
            locking_processes.append(proc)

    return locking_processes


def _terminate_processes_with_confirmation(processes: list) -> bool:
    """Terminate processes after user confirmation.

    Lists the processes locking the worktree, asks for confirmation, then
    terminates them via ``taskkill /F /T`` on Windows (psutil.terminate on
    others).  A process that already exited between detection and termination
    is treated as success -- the lock is gone either way.

    Args:
        processes: List of psutil.Process objects to terminate.

    Returns:
        ``True`` if the user confirmed and termination was attempted, ``False``
        if the user declined or termination of a still-running process failed.
    """
    if not processes:
        return True

    print(
        f"\nFound {len(processes)} process(es) locking the worktree:", file=sys.stderr
    )
    for proc in processes:
        try:
            pid = proc.pid
            name = proc.name()
            cwd = proc.cwd()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            print(
                f"  - PID {proc.pid}: (access denied or already exited)",
                file=sys.stderr,
            )
            continue
        print(f"  - PID {pid} ({name})", file=sys.stderr)
        print(f"    cwd: {cwd}", file=sys.stderr)

    print(
        "\nThe worktree directory cannot be removed while these processes are running.",
        file=sys.stderr,
    )

    try:
        response = (
            input("Terminate these processes to continue? (y/N): ").strip().lower()
        )
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return False
    if response != "y":
        print("Aborted by user.", file=sys.stderr)
        return False

    any_failure = False
    for proc in processes:
        try:
            pid = proc.pid
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            # Process gone before we could terminate it -- lock released.
            continue

        if platform.system() == "Windows":
            # /T kills the process tree (child shells, conhost, etc.).
            result = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                text=True,
                check=False,
            )
            # taskkill returns 128 when the process no longer exists; treat
            # that as success since the lock is already released.
            if result.returncode in (0, 128):
                print(f"  Terminated PID {pid}", file=sys.stderr)
            else:
                print(
                    f"  Failed to terminate PID {pid}: {result.stderr.strip()}",
                    file=sys.stderr,
                )
                any_failure = True
        else:
            try:
                proc.terminate()
                proc.wait(timeout=5)
                print(f"  Terminated PID {pid}", file=sys.stderr)
            except psutil.NoSuchProcess:
                pass  # already gone -- success
            except psutil.TimeoutExpired:
                proc.kill()
                print(f"  Killed PID {pid}", file=sys.stderr)
            except psutil.AccessDenied as e:
                print(f"  Failed to terminate PID {pid}: {e}", file=sys.stderr)
                any_failure = True

    if any_failure:
        return False

    # Give the OS a moment to release directory handles after termination so
    # the immediate rmtree retry does not hit a stale WinError 32.
    time.sleep(1)
    return True


def _force_remove_worktree(worktree_path: Path, base_path: Path) -> bool:
    """Force-remove a worktree directory and clean up git metadata.

    Falls back to shutil.rmtree when ``git worktree remove --force`` fails.
    Handles permission errors via chmod retry.  On Windows, attempts to
    identify and terminate processes locking the directory.  After physical
    removal, runs ``git worktree prune`` to clean stale metadata.

    Args:
        worktree_path: The worktree directory to remove.
        base_path: The main project root directory.

    Returns:
        ``True`` if removal succeeded, ``False`` otherwise.
    """
    print(
        f"git worktree remove failed, force-removing {worktree_path}...",
        file=sys.stderr,
    )

    # Try to find and terminate processes locking the path
    locking_processes = _find_processes_locking_path(worktree_path)
    if locking_processes:
        terminated = _terminate_processes_with_confirmation(locking_processes)
        if not terminated:
            print(
                "Failed to terminate locking processes. "
                "Worktree directory will not be removed.",
                file=sys.stderr,
            )
            return False

    # Attempt removal with a short retry loop to tolerate transient locks:
    # handles may be released a moment after a process is killed, and AV /
    # indexer / Explorer can briefly hold the path.
    for attempt in range(3):
        try:
            shutil.rmtree(worktree_path, onerror=_handle_rmtree_error)
            break
        except OSError as e:
            if attempt < 2:
                time.sleep(0.5)
                continue
            print(
                f"failed to force-remove worktree directory: {e}",
                file=sys.stderr,
            )
            return False

    # Clean up git metadata
    subprocess.run(
        ["git", "worktree", "prune"],
        capture_output=True,
        text=True,
        cwd=base_path,
        check=False,
    )

    return True


def _git_worktree_remove(base_path: Path, worktree_path: Path) -> bool:
    """Remove a git worktree via ``git worktree remove``.

    Tries without ``--force`` first, then retries with ``--force`` to
    handle untracked files (e.g. files added via ``share``).  If both
    fail, falls back to :func:`_force_remove_worktree` (shutil.rmtree
    + git worktree prune).

    Args:
        base_path: The main project root directory.
        worktree_path: The worktree directory to remove.

    Returns:
        ``True`` if removal succeeded, ``False`` otherwise.
    """
    for force in (False, True):
        args = ["git", "worktree", "remove"]
        if force:
            args.append("--force")
        args.append(str(worktree_path))
        result = subprocess.run(
            args, capture_output=True, text=True, cwd=base_path, check=False
        )
        if result.returncode == 0:
            return True
        if force:
            print(
                f"warning: git worktree remove --force failed: {result.stderr.strip()}",
                file=sys.stderr,
            )

    return _force_remove_worktree(worktree_path, base_path)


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


def _copy_content(src: Path, dst: Path) -> bool:
    """Copy the *content* of *src* to *dst*, following any symbolic links.

    Shared fallback for :func:`_copy_symlink` and :func:`_copy_dir` when a
    link-preserving copy is not permitted by the platform.  Failures are
    reported as warnings and do not terminate the share.

    Args:
        src: Source file or directory (may be a symbolic link).
        dst: Destination path.

    Returns:
        ``True`` on success, ``False`` on failure.
    """
    try:
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
        return True
    except OSError as e:
        print(
            f"  warning: share copy failed for '{dst.name}': {e}",
            file=sys.stderr,
        )
        return False


def _copy_symlink(src: Path, dst: Path) -> bool:
    """Copy *src* (a symbolic link) to *dst* as a symbolic link.

    Preserves the link target verbatim, so relative links keep working as
    long as the resolved path still exists from *dst*.  On platforms that
    forbid creating symlinks without elevated privileges (notably Windows
    without Developer Mode / admin rights), falls back to copying the link
    target's content and emits a warning, so the share still succeeds.

    Args:
        src: An existing symbolic link.
        dst: Destination path for the new symbolic link.

    Returns:
        ``True`` if the link (or fallback content copy) was created,
        ``False`` if even the fallback failed.
    """
    try:
        link_target = os.readlink(src)
        # Caution: dst の種別で削除方法を切り分け。実ディレクトリは unlink 不可のため rmtree するが、
        # シンボリックリンクに rmtree を使うとリンク先の実体が破壊される恐れがあるため
        # not dst.is_symlink() で実ディレクトリのみに限定している（issue #9）。
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        elif dst.is_symlink() or dst.exists():
            dst.unlink()
        # Constraint: Windows の os.symlink は対象がディレクトリかを示す引数が必須。誤指定すると
        # OS エラーになるため src.is_dir() で判定。非 Windows では無視される（issue #9、Python os.symlink 仕様）。
        os.symlink(link_target, dst, target_is_directory=src.is_dir())
        return True
    except OSError as e:
        print(
            f"  warning: could not create symlink for '{dst.name}' "
            f"(copying content instead): {e}",
            file=sys.stderr,
        )
        # Note: Windows でシンボリックリンク作成権限がない場合の実体コピーへのフォールバック（issue #9）。
        return _copy_content(src, dst)


def _copy_dir(src: Path, dst: Path) -> bool:
    """Copy directory *src* to *dst*, preserving inner symbolic links.

    Uses :func:`shutil.copytree` with ``symlinks=True`` so that symbolic
    links nested inside the tree are reproduced as links.  On platforms
    that forbid symlink creation, retries with ``symlinks=False`` (content
    copy) and emits a warning.

    Args:
        src: An existing directory (not a symlink itself).
        dst: Destination directory path.

    Returns:
        ``True`` if the copy (preserving or fallback) succeeded,
        ``False`` otherwise.
    """
    try:
        shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=True)
        return True
    except OSError as e:
        print(
            f"  warning: could not preserve symlinks in '{src.name}' "
            f"(copying content instead): {e}",
            file=sys.stderr,
        )
        return _copy_content(src, dst)


def _share_files(base_path: Path, worktree_path: Path, share: SharePatterns) -> None:
    """Copy non-git-managed files matching share patterns into the worktree.

    Symbolic links in the share sources are preserved as links -- both when
    a source *is* a symlink and when a directory contains nested symlinks
    -- keeping structures such as pnpm-style ``node_modules`` intact across
    platforms.  On platforms that forbid symlink creation, the affected
    entry falls back to a content copy with a warning.  Share copy failures
    are otherwise treated as warnings and do not terminate the process.

    Args:
        base_path: The main project root directory.
        worktree_path: The worktree directory to copy into.
        share: Validated share patterns.
    """
    sources = _collect_share_sources(base_path, share)
    if not sources:
        return

    for src in sources:
        rel = src.relative_to(base_path)
        dst = worktree_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)

        # Why: is_symlink() を is_dir() より先に判定している。Path.is_dir() はリンクを辿るため、
        # ディレクトリへのリンクも True になり、先に弾かないと _copy_dir 経由でリンクが実体化し
        # issue #9 の「リンクとして保持」要件を満たせなくなる。
        if src.is_symlink():
            ok = _copy_symlink(src, dst)
        elif src.is_dir():
            ok = _copy_dir(src, dst)
        else:
            ok = _copy_content(src, dst)

        if ok:
            print(f"  shared: {rel}", file=sys.stderr)


def _has_unpushed_commits(worktree_path: Path) -> bool:
    """Check whether the worktree has commits not pushed to any remote.

    A branch whose pull request was squash-merged counts as pushed: the
    merge creates a different commit on the base branch and the PR branch
    is typically auto-deleted, so no remote branch ever contains HEAD.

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
        check=False,
    )
    if upstream.returncode == 0:
        count = subprocess.run(
            ["git", "rev-list", "@{u}..HEAD", "--count"],
            capture_output=True,
            text=True,
            cwd=worktree_path,
            check=False,
        )
        return count.returncode == 0 and int(count.stdout.strip()) > 0

    remote_branches = subprocess.run(
        ["git", "branch", "-r", "--contains", "HEAD"],
        capture_output=True,
        text=True,
        cwd=worktree_path,
        check=False,
    )
    if remote_branches.stdout.strip():
        return False

    # Why: squashマージ後の自動削除でリモースブランチが消えると、HEADを含む
    # リモートrefが存在しなくなりgitだけではマージ済みと証明できない。
    # ghでPR状態を確認し、MERGEDかつマージ時点のHEAD SHAが一致する場合のみ
    # ガードを解除する(マージ後の追加コミットは保護対象のまま)。
    # ghなし・非GitHub・未マージは従来どおりunpushed扱いのまま保護する。
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        cwd=worktree_path,
        check=False,
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        cwd=worktree_path,
        check=False,
    )
    pr = None
    if branch.returncode == 0 and head.returncode == 0:
        pr = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                branch.stdout.strip(),
                "--json",
                "state,headRefOid",
            ],
            capture_output=True,
            text=True,
            cwd=worktree_path,
            check=False,
        )
    if pr is not None and pr.returncode == 0:
        try:
            merged = json.loads(pr.stdout)
        except ValueError:
            merged = {}
        if (
            merged.get("state") == "MERGED"
            and merged.get("headRefOid") == head.stdout.strip()
        ):
            print(
                f"note: PR for branch '{branch.stdout.strip()}' is merged, "
                "continuing finish",
                file=sys.stderr,
            )
            return False

    return True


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
        check=False,
    )
    if result.returncode != 0:
        return name

    branches = [line.strip() for line in result.stdout.splitlines() if line.strip()]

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


def _delete_branch(name: str, cwd: Path) -> None:
    """Delete a local git branch using ``git branch -D``.

    A status message is printed to stderr on both success and failure.
    Failures are treated as non-fatal warnings -- the function does not
    raise or exit the process.

    Args:
        name: Branch name to delete.
        cwd: Working directory where the git command is executed.
    """
    result = subprocess.run(
        ["git", "branch", "-D", name],
        capture_output=True,
        text=True,
        cwd=cwd,
        check=False,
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
        result = subprocess.run(cmd, shell=True, cwd=cwd, check=False)
        if result.returncode != 0:
            _error(f"command failed (exit {result.returncode}): {cmd}", error_code)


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

    toml_path = worktree_path / ".foresto.toml"
    if not toml_path.exists():
        # Why: .gitignore修正(issue #27)と同じ方針で、ユーザープロジェクトファイルへの書き込みは
        # UTF-8を明示する。テンプレートは現在ASCII-onlyだが、ロケール非依存を保つ
        toml_path.write_text(
            "[start]\n"
            '# commands = ["npm install"]\n'
            '# share = [".env", "node_modules"]\n'
            "\n"
            "[finish]\n"
            '# commands = ["npm install"]\n',
            encoding="utf-8",
        )
        print("created .foresto.toml", file=sys.stderr)

    if config.start.share.patterns:
        print("sharing non-git files...", file=sys.stderr)
        _share_files(base_path, worktree_path, config.start.share)

    if config.start.commands:
        print("running start commands...", file=sys.stderr)
        _run_commands(config.start.commands, worktree_path, error_code=5)

    return f".worktrees/{name}"


def cmd_finish(name: str, *, no_pull: bool = False) -> None:
    """Remove a git worktree, pull latest changes, and delete the branch.

    Removes the worktree at ``.worktrees/<name>``, runs ``git pull``
    on the current branch (unless *no_pull* is ``True``), deletes the local
    branch, then runs any finish commands defined in the project configuration.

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
    removal_success = _git_worktree_remove(cwd, worktree_path)

    if not removal_success:
        print(
            f"warning: failed to remove worktree directory '{name}'. "
            "Continuing with branch deletion and finish commands.",
            file=sys.stderr,
        )

    if not no_pull:
        index_lock = cwd / ".git" / "index.lock"
        if index_lock.exists():
            print("removing stale .git/index.lock", file=sys.stderr)
            index_lock.unlink()

        print("running: git pull", file=sys.stderr)
        result = subprocess.run(
            ["git", "pull"], cwd=cwd, capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            _error(f"git pull failed: {result.stderr.strip()}", 10)

    resolved = _resolve_branch_name(name, cwd)
    if resolved is None:
        print(
            f"warning: branch '{name}' not found, skipping deletion",
            file=sys.stderr,
        )
    else:
        _delete_branch(resolved, cwd)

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
